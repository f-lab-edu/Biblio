import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from loguru import logger

from src.infra.queue.consumer import (
    InterruptedHandoffPending,
    MessageDispatchError,
    PipelineWorkerConsumer,
    StageDispatchContext,
    StageHandlerResult,
)
from src.infra.queue.broker import BrokerMessage
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.schemas import MessageEnvelope, MessageType


class _Claim:
    def __init__(self, *, should_execute: bool, reason: str) -> None:
        self.should_execute = should_execute
        self.reason = reason


class _StageMessageClaimer:
    def __init__(self, *, should_execute: bool) -> None:
        self.should_execute = should_execute
        self.seen_message_ids: list[int] = []

    async def claim_for_execution(self, message, message_id):
        del message
        self.seen_message_ids.append(message_id)
        return _Claim(
            should_execute=self.should_execute,
            reason="stale_message_id",
        )


@pytest.mark.asyncio
async def test_consumer_dispatches_handler() -> None:
    seen: list[str] = []

    def handler(envelope):
        seen.append(str(envelope.trace_id))

    consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: handler})
    payload = {
        "message_type": MessageType.PREPROCESS_REQUEST.value,
        "payload_version": "v2",
        "trace_id": str(uuid4()),
        "attempt": 1,
        "video_ids": [str(uuid4())],
        "issued_at": "2024-01-01T00:00:00Z",
    }

    envelope = await consumer.consume(payload)
    assert seen == [str(envelope.trace_id)]


@pytest.mark.asyncio
async def test_consumer_raises_without_handler() -> None:
    def noop(_):
        return None

    consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: noop})
    payload = {
        "message_type": MessageType.DELETE_REQUEST.value,
        "payload_version": "v2",
        "trace_id": str(uuid4()),
        "attempt": 1,
        "video_ids": [str(uuid4())],
        "issued_at": "2024-01-01T00:00:00Z",
    }

    with pytest.raises(MessageDispatchError):
        await consumer.consume(payload)


@pytest.mark.asyncio
async def test_run_once_logs_dispatch_start() -> None:
    def noop(_):
        return None

    broker = InMemoryBrokerClient()
    consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: noop})
    await broker.enqueue(
        "PREPROCESS_REQUEST",
        {
            "message_type": MessageType.PREPROCESS_REQUEST.value,
            "payload_version": "v2",
            "trace_id": str(uuid4()),
            "attempt": 1,
            "video_ids": [str(uuid4())],
            "issued_at": "2026-08-13T11:59:59Z",
        },
    )
    records: list[dict] = []
    sink_id = logger.add(lambda log_message: records.append(log_message.record))
    try:
        processed = await consumer.run_once(broker, "PREPROCESS_REQUEST")
    finally:
        logger.remove(sink_id)

    assert processed is True
    assert any(
        record["message"].startswith("queue.message.started ") for record in records
    )


@pytest.mark.asyncio
async def test_stage_handler_receives_pgmq_dispatch_context() -> None:
    seen: list[StageDispatchContext] = []

    def handler(context):
        seen.append(context)

    broker = InMemoryBrokerClient()
    consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handler})
    await broker.enqueue(
        "NORMALIZE_VIDEO",
        {
            "message_type": "NORMALIZE_VIDEO",
            "payload_version": "v1",
            "trace_id": str(uuid4()),
            "attempt": 1,
            "pipeline_run_id": str(uuid4()),
            "video_id": str(uuid4()),
            "pipeline_version": "pipeline-v1",
            "issued_at": "2026-08-20T09:00:00Z",
        },
    )

    processed = await consumer.run_once(broker, "NORMALIZE_VIDEO")

    assert processed is True
    assert len(seen) == 1
    assert isinstance(seen[0], StageDispatchContext)
    assert seen[0].message.message_type is MessageType.NORMALIZE_VIDEO
    assert seen[0].message_id == 1
    assert seen[0].read_count == 1
    assert broker.acked_receipts == ["NORMALIZE_VIDEO:1"]


@pytest.mark.asyncio
async def test_stale_stage_message_is_acked_without_running_handler() -> None:
    claimer = _StageMessageClaimer(should_execute=False)
    broker = InMemoryBrokerClient()
    consumer = PipelineWorkerConsumer(
        {},
        stage_message_claimer=claimer,
    )
    await broker.enqueue(
        "NORMALIZE_VIDEO",
        {
            "message_type": "NORMALIZE_VIDEO",
            "payload_version": "v1",
            "trace_id": str(uuid4()),
            "attempt": 1,
            "pipeline_run_id": str(uuid4()),
            "video_id": str(uuid4()),
            "pipeline_version": "pipeline-v1",
            "issued_at": "2026-08-20T09:00:00Z",
        },
    )

    processed = await consumer.run_once(broker, "NORMALIZE_VIDEO")

    assert processed is True
    assert claimer.seen_message_ids == [1]
    assert broker.acked_receipts == ["NORMALIZE_VIDEO:1"]


@pytest.mark.asyncio
async def test_stage_failure_logs_retryable_terminal_and_does_not_ack() -> None:
    claimer = _StageMessageClaimer(should_execute=True)

    def failing_handler(_context):
        raise RuntimeError("provider unavailable")

    broker = InMemoryBrokerClient()
    consumer = PipelineWorkerConsumer(
        {MessageType.NORMALIZE_VIDEO: failing_handler},
        stage_message_claimer=claimer,
    )
    await broker.enqueue(
        "NORMALIZE_VIDEO",
        {
            "message_type": "NORMALIZE_VIDEO",
            "payload_version": "v1",
            "trace_id": str(uuid4()),
            "attempt": 1,
            "pipeline_run_id": str(uuid4()),
            "video_id": str(uuid4()),
            "pipeline_version": "pipeline-v1",
            "issued_at": "2026-08-20T09:00:00Z",
        },
    )
    records: list[dict] = []
    sink_id = logger.add(lambda message: records.append(message.record))
    try:
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await consumer.run_once(broker, "NORMALIZE_VIDEO")
    finally:
        logger.remove(sink_id)

    lifecycle_events = [
        record["extra"].get("event_name")
        for record in records
        if record["extra"].get("event_name")
    ]
    assert lifecycle_events == [
        "pipeline.work.started",
        "pipeline.work.retryable_failed",
    ]
    assert broker.acked_receipts == []


@pytest.mark.asyncio
async def test_terminal_stage_failure_is_logged_and_acked() -> None:
    claimer = _StageMessageClaimer(should_execute=True)

    def terminal_handler(_context):
        return StageHandlerResult("FAILED", failure_code="INVALID_REQUEST")

    broker = InMemoryBrokerClient()
    consumer = PipelineWorkerConsumer(
        {MessageType.NORMALIZE_VIDEO: terminal_handler},
        stage_message_claimer=claimer,
    )
    await broker.enqueue(
        "NORMALIZE_VIDEO",
        {
            "message_type": "NORMALIZE_VIDEO",
            "payload_version": "v1",
            "trace_id": str(uuid4()),
            "attempt": 1,
            "pipeline_run_id": str(uuid4()),
            "video_id": str(uuid4()),
            "pipeline_version": "pipeline-v1",
            "issued_at": "2026-08-20T09:00:00Z",
        },
    )
    records: list[dict] = []
    sink_id = logger.add(lambda message: records.append(message.record))
    try:
        processed = await consumer.run_once(broker, "NORMALIZE_VIDEO")
    finally:
        logger.remove(sink_id)

    assert processed is True
    assert broker.acked_receipts == ["NORMALIZE_VIDEO:1"]
    assert any(
        record["extra"].get("event_name") == "pipeline.work.failed"
        for record in records
    )


def test_non_domain_error_code_is_not_used_as_failure_code() -> None:
    class _LibraryError(RuntimeError):
        code = "gkpj"

    assert (
        PipelineWorkerConsumer._failure_code(_LibraryError("database error"))
        == "_LibraryError"
    )


def test_consumer_logs_queue_wait_when_dispatch_starts() -> None:
    consumer = PipelineWorkerConsumer({})
    trace_id = uuid4()
    video_id = uuid4()
    envelope = MessageEnvelope.model_validate(
        {
            "message_type": MessageType.PREPROCESS_REQUEST.value,
            "payload_version": "v2",
            "trace_id": str(trace_id),
            "attempt": 2,
            "video_ids": [str(video_id)],
            "issued_at": "2026-08-13T11:59:59Z",
        }
    )
    message = BrokerMessage(
        receipt_handle="42",
        payload=envelope.model_dump(mode="json"),
        enqueued_at=datetime(2026, 8, 13, 12, 0, tzinfo=UTC),
        read_ct=3,
    )
    started_at = datetime(2026, 8, 13, 12, 0, 2, 500_000, tzinfo=UTC)
    records: list[dict] = []
    sink_id = logger.add(lambda log_message: records.append(log_message.record))
    try:
        consumer._log_dispatch_started(
            envelope=envelope,
            message=message,
            started_at=started_at,
        )
    finally:
        logger.remove(sink_id)

    dispatch_record = next(
        record for record in records if record["message"].startswith("queue.message.started ")
    )
    assert dispatch_record["extra"]["trace_id"] == str(trace_id)
    assert dispatch_record["extra"]["video_id"] == str(video_id)
    assert dispatch_record["extra"]["attempt"] == 2
    assert dispatch_record["extra"]["read_ct"] == 3
    assert dispatch_record["extra"]["queue_wait_ms"] == pytest.approx(2500.0)
    assert dispatch_record["extra"]["issued_at"] == "2026-08-13T11:59:59+00:00"
    assert dispatch_record["extra"]["enqueued_at"] == "2026-08-13T12:00:00+00:00"
    assert dispatch_record["extra"]["started_at"] == "2026-08-13T12:00:02.500000+00:00"
    assert "queue_wait_ms=2500.0 attempt=2 read_ct=3" in dispatch_record["message"]


@pytest.mark.asyncio
async def test_run_forever_stops_before_polling_another_message() -> None:
    broker = InMemoryBrokerClient()
    stop_event = asyncio.Event()
    handled = 0

    async def handler(_envelope) -> None:
        nonlocal handled
        handled += 1
        stop_event.set()

    consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: handler})
    for _ in range(2):
        await broker.enqueue(
            "PREPROCESS_REQUEST",
            {
                "message_type": "PREPROCESS_REQUEST",
                "payload_version": "v2",
                "trace_id": str(uuid4()),
                "attempt": 1,
                "video_ids": [str(uuid4())],
                "issued_at": "2024-01-01T00:00:00Z",
            },
        )

    await consumer.run_forever(
        broker,
        ["PREPROCESS_REQUEST"],
        poll_interval_sec=0.01,
        stop_event=stop_event,
    )

    assert handled == 1
    assert len(await broker.consume("PREPROCESS_REQUEST", limit=2)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("during_shutdown", [False, True])
async def test_cancelled_delivery_fails_the_session_only_outside_shutdown(during_shutdown: bool):
    broker = InMemoryBrokerClient()
    shutdown = asyncio.Event()
    await broker.enqueue("PREPROCESS_REQUEST", {
        "message_type": "PREPROCESS_REQUEST", "payload_version": "v2",
        "trace_id": str(uuid4()), "attempt": 1, "video_ids": [str(uuid4())],
        "issued_at": "2024-01-01T00:00:00Z",
    })

    def cancel(_):
        if during_shutdown:
            shutdown.set()
        raise asyncio.CancelledError

    consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: cancel})
    session = consumer.run_forever(
        broker, ["PREPROCESS_REQUEST"], poll_interval_sec=0.01, stop_event=shutdown
    )
    async with asyncio.timeout(2):
        if during_shutdown:
            await session
        else:
            with pytest.raises(ExceptionGroup) as caught:
                await session
            assert any("Delivery cancelled" in str(error) for error in caught.value.exceptions)


class _SingleMessageBroker:
    def __init__(self, message: BrokerMessage) -> None:
        self._messages = [message]
        self.acked: list[tuple[str, str]] = []
        self.retried: list[tuple[str, str, int]] = []
        self.quarantined: list[tuple[str, str]] = []

    async def enqueue(self, queue_name: str, payload: dict) -> None:
        del queue_name, payload

    async def consume(self, queue_name: str, *, limit: int = 1) -> list[BrokerMessage]:
        del queue_name, limit
        if not self._messages:
            return []
        return [self._messages.pop(0)]

    async def retry(self, queue_name: str, message: BrokerMessage, delay_sec: int) -> None:
        self.retried.append((queue_name, message.receipt_handle, delay_sec))

    async def ack(self, queue_name: str, receipt_handle: str) -> None:
        self.acked.append((queue_name, receipt_handle))

    async def quarantine(self, queue_name: str, receipt_handle: str) -> None:
        self.quarantined.append((queue_name, receipt_handle))


class TestInterruptedHandoffHandling:
    @pytest.mark.asyncio
    async def test_stage_context_carries_handoff_count_and_preserves_single_handoff(self) -> None:
        from src.services.stage_delivery import execute_stage

        executed: list[tuple[int, int]] = []
        failed: list[tuple[int, str]] = []

        async def handler(context: StageDispatchContext) -> StageHandlerResult:
            async def run() -> StageHandlerResult:
                executed.append((context.read_count, context.handoff_count))
                return StageHandlerResult("SUCCEEDED")

            async def fail(message, *, message_id: int, failure_code: str) -> bool:
                del message
                failed.append((message_id, failure_code))
                return True

            return await execute_stage(
                context,
                max_delivery_attempts=3,
                max_interrupted_handoffs=2,
                execute=run,
                fail=fail,
            )

        broker = _SingleMessageBroker(
            BrokerMessage(
                receipt_handle="7",
                payload={
                    "message_type": "NORMALIZE_VIDEO",
                    "payload_version": "v1",
                    "trace_id": str(uuid4()),
                    "attempt": 1,
                    "pipeline_run_id": str(uuid4()),
                    "video_id": str(uuid4()),
                    "pipeline_version": "pipeline-v1",
                    "issued_at": "2026-08-20T09:00:00Z",
                },
                enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC),
                read_ct=1,
                handoff_count=1,
            )
        )
        consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handler})

        assert await consumer.run_once(broker, "NORMALIZE_VIDEO") is True
        assert executed == [(1, 1)]
        assert failed == []
        assert broker.acked == [("NORMALIZE_VIDEO", "7")]

    @pytest.mark.asyncio
    async def test_stage_exceeding_handoff_limit_fails_without_executing_and_acks(self) -> None:
        from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
        from src.services.stage_delivery import execute_stage

        executed = 0
        failed: list[tuple[int, str]] = []

        async def handler(context: StageDispatchContext) -> StageHandlerResult:
            async def run() -> StageHandlerResult:
                nonlocal executed
                executed += 1
                return StageHandlerResult("SUCCEEDED")

            async def fail(message, *, message_id: int, failure_code: str) -> bool:
                del message
                failed.append((message_id, failure_code))
                return True

            return await execute_stage(
                context,
                max_delivery_attempts=3,
                max_interrupted_handoffs=2,
                execute=run,
                fail=fail,
            )

        broker = _SingleMessageBroker(
            BrokerMessage(
                receipt_handle="9",
                payload={
                    "message_type": "NORMALIZE_VIDEO",
                    "payload_version": "v1",
                    "trace_id": str(uuid4()),
                    "attempt": 1,
                    "pipeline_run_id": str(uuid4()),
                    "video_id": str(uuid4()),
                    "pipeline_version": "pipeline-v1",
                    "issued_at": "2026-08-20T09:00:00Z",
                },
                enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC),
                read_ct=1,
                handoff_count=3,
            )
        )
        consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handler})

        assert await consumer.run_once(broker, "NORMALIZE_VIDEO") is True
        assert executed == 0
        assert failed == [(9, INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE)]
        assert broker.acked == [("NORMALIZE_VIDEO", "9")]
        assert broker.retried == []

    @pytest.mark.asyncio
    async def test_single_handoff_still_preserves_normal_business_retries(self) -> None:
        from src.services.stage_delivery import execute_stage

        failed: list[str] = []

        async def handler(context: StageDispatchContext) -> StageHandlerResult:
            async def run() -> StageHandlerResult:
                raise RuntimeError("transient upstream error")

            async def fail(message, *, message_id: int, failure_code: str) -> bool:
                del message, message_id
                failed.append(failure_code)
                return True

            return await execute_stage(
                context,
                max_delivery_attempts=3,
                max_interrupted_handoffs=2,
                execute=run,
                fail=fail,
            )

        broker = _SingleMessageBroker(
            BrokerMessage(
                receipt_handle="12",
                payload={
                    "message_type": "NORMALIZE_VIDEO",
                    "payload_version": "v1",
                    "trace_id": str(uuid4()),
                    "attempt": 1,
                    "pipeline_run_id": str(uuid4()),
                    "video_id": str(uuid4()),
                    "pipeline_version": "pipeline-v1",
                    "issued_at": "2026-08-20T09:00:00Z",
                },
                enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC),
                read_ct=1,
                handoff_count=1,
            )
        )
        consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handler})

        with pytest.raises(RuntimeError, match="transient upstream error"):
            await consumer.run_once(broker, "NORMALIZE_VIDEO")
        assert failed == []
        assert broker.acked == []
        assert broker.retried == [("NORMALIZE_VIDEO", "12", 1)]

    @pytest.mark.asyncio
    async def test_envelope_exceeding_handoff_limit_invokes_failure_hook_and_acks(self) -> None:
        from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE

        called = 0
        failures: list[tuple[MessageEnvelope, str]] = []

        def handler(_envelope: MessageEnvelope) -> None:
            nonlocal called
            called += 1

        def on_limit(envelope: MessageEnvelope, failure_code: str) -> None:
            failures.append((envelope, failure_code))

        broker = _SingleMessageBroker(
            BrokerMessage(
                receipt_handle="15",
                payload={
                    "message_type": "PREPROCESS_REQUEST",
                    "payload_version": "v2",
                    "trace_id": str(uuid4()),
                    "attempt": 1,
                    "video_ids": [str(uuid4())],
                    "issued_at": "2026-08-20T09:00:00Z",
                },
                enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC),
                read_ct=1,
                handoff_count=3,
            )
        )
        consumer = PipelineWorkerConsumer(
            {MessageType.PREPROCESS_REQUEST: handler},
            max_interrupted_handoffs=2,
            envelope_failure_handler=on_limit,
        )

        assert await consumer.run_once(broker, "PREPROCESS_REQUEST") is True
        assert called == 0
        assert len(failures) == 1
        assert failures[0][1] == INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
        assert broker.acked == [("PREPROCESS_REQUEST", "15")]


def _delete_payload(message_type: str) -> dict:
    payload = {
        "message_type": message_type,
        "payload_version": "v2",
        "trace_id": str(uuid4()),
        "attempt": 1,
        "issued_at": "2026-08-20T09:00:00Z",
    }
    if message_type == "DELETE_REQUEST":
        payload["video_ids"] = [str(uuid4())]
    else:
        payload["project_id"] = str(uuid4())
    return payload


class TestDeleteEnvelopeHandoffs:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("message_type", ["DELETE_REQUEST", "PROJECT_DELETE_REQUEST"])
    async def test_delete_beyond_handoff_limit_is_quarantined_without_running(
        self, message_type: str,
    ) -> None:
        handled: list[str] = []
        broker = _SingleMessageBroker(BrokerMessage(
            receipt_handle="21", payload=_delete_payload(message_type),
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=1, handoff_count=3,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType(message_type): lambda envelope: handled.append(message_type)},
            max_interrupted_handoffs=2,
        )

        assert await consumer.run_once(broker, message_type) is True
        assert handled == []
        assert broker.quarantined == [(message_type, "21")]
        assert broker.acked == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message_type", ["DELETE_REQUEST", "PROJECT_DELETE_REQUEST"])
    async def test_delete_at_handoff_limit_still_runs_and_acks(self, message_type: str) -> None:
        handled: list[str] = []
        broker = _SingleMessageBroker(BrokerMessage(
            receipt_handle="24", payload=_delete_payload(message_type),
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=1, handoff_count=2,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType(message_type): lambda envelope: handled.append(message_type)},
            max_interrupted_handoffs=2,
        )

        assert await consumer.run_once(broker, message_type) is True
        assert handled == [message_type]
        assert broker.acked == [(message_type, "24")]
        assert broker.quarantined == []

    @pytest.mark.asyncio
    async def test_delete_quarantine_failure_is_not_acked(self) -> None:
        class _FailingQuarantineBroker(_SingleMessageBroker):
            async def quarantine(self, queue_name: str, receipt_handle: str) -> None:
                raise RuntimeError("Quarantine lost ownership of the delivery")

        broker = _FailingQuarantineBroker(BrokerMessage(
            receipt_handle="25", payload=_delete_payload("DELETE_REQUEST"),
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=1, handoff_count=9,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType.DELETE_REQUEST: lambda _envelope: None}, max_interrupted_handoffs=2,
        )

        with pytest.raises(RuntimeError, match="lost ownership"):
            await consumer.run_once(broker, "DELETE_REQUEST")
        assert broker.acked == []

    @pytest.mark.asyncio
    async def test_delete_below_handoff_limit_failure_is_retried_not_acked(self) -> None:
        def failing_delete(_envelope: MessageEnvelope) -> None:
            raise RuntimeError("storage unavailable")

        broker = _SingleMessageBroker(BrokerMessage(
            receipt_handle="22", payload=_delete_payload("DELETE_REQUEST"),
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=1, handoff_count=1,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType.DELETE_REQUEST: failing_delete}, max_interrupted_handoffs=2,
        )

        with pytest.raises(RuntimeError, match="storage unavailable"):
            await consumer.run_once(broker, "DELETE_REQUEST")
        assert broker.acked == []
        assert broker.retried == [("DELETE_REQUEST", "22", 1)]

    @pytest.mark.asyncio
    async def test_preprocess_failure_hook_error_keeps_message_for_retry(self) -> None:
        def broken_hook(_envelope: MessageEnvelope, _code: str) -> None:
            raise RuntimeError("database unavailable")

        broker = _SingleMessageBroker(BrokerMessage(
            receipt_handle="23",
            payload={
                "message_type": "PREPROCESS_REQUEST", "payload_version": "v2",
                "trace_id": str(uuid4()), "attempt": 1, "video_ids": [str(uuid4())],
                "issued_at": "2026-08-20T09:00:00Z",
            },
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=1, handoff_count=9,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType.PREPROCESS_REQUEST: lambda _envelope: None},
            max_interrupted_handoffs=2, envelope_failure_handler=broken_hook,
        )

        with pytest.raises(RuntimeError, match="database unavailable"):
            await consumer.run_once(broker, "PREPROCESS_REQUEST")
        assert broker.acked == []
        assert broker.retried == [("PREPROCESS_REQUEST", "23", 1)]

    @pytest.mark.asyncio
    async def test_preprocess_with_live_claim_is_retried_not_acked(self) -> None:
        broker = _SingleMessageBroker(BrokerMessage(
            receipt_handle="26",
            payload={
                "message_type": "PREPROCESS_REQUEST", "payload_version": "v2",
                "trace_id": str(uuid4()), "attempt": 1, "video_ids": [str(uuid4())],
                "issued_at": "2026-08-20T09:00:00Z",
            },
            enqueued_at=datetime(2026, 8, 20, 9, 0, tzinfo=UTC), read_ct=2, handoff_count=9,
        ))
        consumer = PipelineWorkerConsumer(
            {MessageType.PREPROCESS_REQUEST: lambda _envelope: None},
            max_interrupted_handoffs=2, envelope_failure_handler=lambda _e, _c: False,
        )

        with pytest.raises(InterruptedHandoffPending):
            await consumer.run_once(broker, "PREPROCESS_REQUEST")
        assert broker.acked == []
        assert broker.quarantined == []
        assert broker.retried == [("PREPROCESS_REQUEST", "26", 2)]
