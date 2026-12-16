import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Literal, Protocol

from loguru import logger

from src.infra.ai.retry_policy import (
    INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
    delivery_delay_seconds,
    stage_failure_code,
)
from src.infra.queue.broker import BrokerClient, BrokerMessage
from src.schemas.messages import (
    MessageEnvelope,
    MessageType,
    QueueMessage,
    StageMessage,
    StageMessageBase,
    parse_queue_message,
)
from src.telemetry.pipeline_events import (
    PipelineWorkLogContext,
    emit_pipeline_work_event,
    work_log_context_from_message,
)


@dataclass(frozen=True, slots=True)
class StageDispatchContext:
    message: StageMessage
    message_id: int
    read_count: int
    enqueued_at: datetime
    queue_name: str
    started_at: datetime
    queue_wait_ms: float
    handoff_count: int = 0


@dataclass(frozen=True, slots=True)
class StageHandlerResult:
    outcome: Literal["SUCCEEDED", "FAILED", "SKIPPED"]
    failure_code: str | None = None
    reason: str | None = None
    reused: bool = False


HandlerInput = MessageEnvelope | StageDispatchContext
MessageHandler = Callable[
    [HandlerInput],
    Awaitable[StageHandlerResult | None] | StageHandlerResult | None,
]
# Returns False when the envelope still has a live owner and must be retried later.
EnvelopeFailureHandler = Callable[
    [MessageEnvelope, str],
    Awaitable[bool | None] | bool | None,
]


class InterruptedHandoffPending(RuntimeError):
    """The interrupted envelope still has a live owner; keep the message and retry later."""


class StageMessageClaim(Protocol):
    should_execute: bool
    reason: str
    state_changed_at: datetime | None


class StageMessageClaimer(Protocol):
    async def claim_for_execution(
        self,
        message: StageMessage,
        message_id: int,
    ) -> StageMessageClaim: ...

    async def cancel_if_deleting(self, message: StageMessage, message_id: int) -> None: ...


@dataclass(frozen=True, slots=True)
class _ExecutableStageMessageClaim:
    should_execute: bool = True
    reason: str = "claimer_not_configured"
    state_changed_at: datetime | None = None


class MessageDispatchError(Exception):
    pass


class PipelineWorkerConsumer:
    def __init__(
        self,
        handlers: dict[MessageType, MessageHandler],
        *,
        stage_message_claimer: StageMessageClaimer | None = None,
        max_interrupted_handoffs: int | None = None,
        envelope_failure_handler: EnvelopeFailureHandler | None = None,
    ) -> None:
        self._handlers = handlers.copy()
        self._stage_message_claimer = stage_message_claimer
        self._max_interrupted_handoffs = max_interrupted_handoffs
        self._envelope_failure_handler = envelope_failure_handler

    async def consume(
        self,
        raw_message: Mapping[str, Any] | MessageEnvelope,
    ) -> MessageEnvelope:
        message = (
            raw_message
            if isinstance(raw_message, MessageEnvelope)
            else MessageEnvelope.model_validate(dict(raw_message))
        )
        await self._dispatch(message, message)
        return message

    async def _dispatch(
        self,
        message: QueueMessage,
        handler_input: HandlerInput,
    ) -> StageHandlerResult | None:
        handler = self._handlers.get(message.message_type)
        if handler is None:
            logger.bind(
                trace_id=message.trace_id,
                video_id=self._target_label(message),
            ).error(
                "received queue message without handler for {}",
                message.message_type.value,
            )
            raise MessageDispatchError(
                f"No handler registered for {message.message_type.value}"
            )

        logger.bind(
            trace_id=message.trace_id,
            video_id=self._target_label(message),
        ).info(
            "dispatching queue message"
        )
        result = handler(handler_input)
        if inspect.isawaitable(result):
            return await result
        return result

    async def run_once(self, broker: BrokerClient, queue_name: str) -> bool:
        messages = await broker.consume(queue_name, limit=1)
        if not messages:
            return False

        await self._deliver(broker, queue_name, messages[0])
        return True

    async def _deliver(
        self, broker: BrokerClient, queue_name: str, message: BrokerMessage,
    ) -> None:
        try:
            quarantine = await self._process_delivery(queue_name, message)
        except Exception:
            await broker.retry(queue_name, message, delivery_delay_seconds(message.read_ct))
            raise
        if quarantine:
            await broker.quarantine(queue_name, message.receipt_handle)
        else:
            await broker.ack(queue_name, message.receipt_handle)

    async def _process_delivery(
        self, queue_name: str, message: BrokerMessage,
    ) -> bool:
        """Return True when the delivery must be quarantined instead of acknowledged."""
        queue_message = parse_queue_message(message.payload)
        if queue_message.message_type.value != queue_name:
            raise MessageDispatchError("Wrong message type for delivery queue")
        started_at = datetime.now(UTC)
        self._log_dispatch_started(
            envelope=queue_message,
            message=message,
            started_at=started_at,
        )
        if isinstance(queue_message, StageMessageBase):
            queue_wait_ms = (started_at - message.enqueued_at).total_seconds() * 1000
            context = StageDispatchContext(
                message=queue_message,
                message_id=self._parse_message_id(message.receipt_handle),
                read_count=message.read_ct,
                enqueued_at=message.enqueued_at,
                queue_name=queue_name,
                started_at=started_at,
                queue_wait_ms=queue_wait_ms,
                handoff_count=message.handoff_count,
            )
            claim = await self._claim_stage_message(context)
            if claim.should_execute:
                await self._dispatch_stage_message(
                    queue_message,
                    context,
                    state_changed_at=getattr(claim, "state_changed_at", None),
                )
            return False
        if self._exceeds_handoff_limit(queue_message, message):
            return await self._handle_interrupted_envelope(queue_name, queue_message, message)
        await self._dispatch(queue_message, queue_message)
        return False

    def _exceeds_handoff_limit(self, envelope: QueueMessage, message: BrokerMessage) -> bool:
        return (
            self._max_interrupted_handoffs is not None
            and message.handoff_count > self._max_interrupted_handoffs
            and isinstance(envelope, MessageEnvelope)
        )

    async def _handle_interrupted_envelope(
        self,
        queue_name: str,
        envelope: MessageEnvelope,
        message: BrokerMessage,
    ) -> bool:
        logger.bind(
            trace_id=str(envelope.trace_id),
            video_id=self._target_label(envelope),
            queue_name=queue_name,
            message_id=message.receipt_handle,
            read_ct=message.read_ct,
            handoff_count=message.handoff_count,
            failure_code=INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
        ).error("stopping automatic redelivery after exceeding interrupted handoff limit")
        if not envelope.is_preprocess:
            # Delete requests have no failed state to record. The archived receipt and the
            # retained handoff row are the durable record an operator requeues.
            return True
        if self._envelope_failure_handler is None:
            return False
        result = self._envelope_failure_handler(
            envelope, INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
        )
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            raise InterruptedHandoffPending(
                "Interrupted preprocess message still has a live processing claim"
            )
        return False

    async def _dispatch_stage_message(
        self,
        message: StageMessage,
        context: StageDispatchContext,
        *,
        state_changed_at: datetime | None,
    ) -> None:
        work_context = work_log_context_from_message(
            message,
            message_id=context.message_id,
            read_ct=context.read_count,
        )
        emit_pipeline_work_event(
            "pipeline.work.started",
            work_context,
            timestamp_utc=state_changed_at or context.started_at,
            queue_wait_ms=context.queue_wait_ms,
        )
        execution_started_at = perf_counter()
        try:
            result = await self._dispatch(message, context)
            if result and result.outcome == "SKIPPED" and self._stage_message_claimer is not None:
                await self._stage_message_claimer.cancel_if_deleting(message, context.message_id)
        except Exception as error:
            emit_pipeline_work_event(
                "pipeline.work.retryable_failed",
                work_context,
                level="ERROR",
                execution_ms=(perf_counter() - execution_started_at) * 1000,
                failure_code=self._failure_code(error),
                retryable=True,
            )
            raise
        execution_ms = (perf_counter() - execution_started_at) * 1000
        self._log_stage_outcome(work_context, result, execution_ms)

    @staticmethod
    def _log_stage_outcome(
        work_context: PipelineWorkLogContext,
        result: StageHandlerResult | None,
        execution_ms: float,
    ) -> None:
        if result is None or result.outcome == "SUCCEEDED":
            emit_pipeline_work_event(
                "pipeline.work.succeeded",
                work_context,
                execution_ms=execution_ms,
                reused=bool(result and result.reused),
            )
            return
        if result.outcome == "FAILED":
            emit_pipeline_work_event(
                "pipeline.work.failed",
                work_context,
                level="ERROR",
                execution_ms=execution_ms,
                failure_code=result.failure_code or "UNKNOWN",
                retryable=False,
            )
            return
        emit_pipeline_work_event(
            "pipeline.work.skipped",
            work_context,
            execution_ms=execution_ms,
            reason=result.reason or "handler_skipped",
        )

    async def _claim_stage_message(
        self,
        context: StageDispatchContext,
    ) -> StageMessageClaim:
        if self._stage_message_claimer is None:
            return _ExecutableStageMessageClaim()

        claim = await self._stage_message_claimer.claim_for_execution(
            context.message,
            context.message_id,
        )
        if not claim.should_execute:
            emit_pipeline_work_event(
                "pipeline.work.skipped",
                work_log_context_from_message(
                    context.message,
                    message_id=context.message_id,
                    read_ct=context.read_count,
                ),
                reason=claim.reason,
            )
        return claim

    async def run_until_empty(self, broker: BrokerClient, queue_names: list[str]) -> int:
        processed = 0
        keep_running = True
        while keep_running:
            keep_running = False
            for queue_name in queue_names:
                if await self.run_once(broker, queue_name):
                    processed += 1
                    keep_running = True
        return processed

    async def run_forever(
        self,
        broker: BrokerClient,
        queue_names: list[str],
        *,
        concurrency: int = 1,
        poll_interval_sec: float = 1.0,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """One poller per queue, with no prefetch beyond available local capacity."""
        shutdown = stop_event or asyncio.Event()
        places = asyncio.Semaphore(concurrency)

        def check_delivery_cancellation(queue_name: str, error: asyncio.CancelledError) -> None:
            if not shutdown.is_set():
                # A cancelled child alone would leave a live session holding an invisible delivery.
                raise RuntimeError(f"Delivery cancelled on {queue_name}") from error

        async def execute(queue_name: str, message: BrokerMessage) -> None:
            try:
                await self._deliver(broker, queue_name, message)
            except asyncio.CancelledError as error:
                check_delivery_cancellation(queue_name, error)
                raise
            except Exception:
                logger.exception("error processing message from {}", queue_name)
            finally:
                places.release()

        async def poll(tasks: asyncio.TaskGroup) -> None:
            while not shutdown.is_set():
                processed = False
                for queue_name in queue_names:
                    await places.acquire()
                    if shutdown.is_set():
                        places.release()
                        return
                    messages = await broker.consume(queue_name, limit=1)
                    if messages:
                        tasks.create_task(execute(queue_name, messages[0]))
                        processed = True
                    else:
                        places.release()
                if not processed:
                    try:
                        await asyncio.wait_for(shutdown.wait(), timeout=poll_interval_sec)
                    except TimeoutError:
                        pass

        async with asyncio.TaskGroup() as tasks:
            await poll(tasks)

    def _log_dispatch_started(
        self,
        *,
        envelope: QueueMessage,
        message: BrokerMessage,
        started_at: datetime,
    ) -> None:
        queue_wait_ms = (
            started_at - message.enqueued_at
        ).total_seconds() * 1000

        logger.bind(
            trace_id=str(envelope.trace_id),
            video_id=self._target_label(envelope),
            attempt=envelope.attempt,
            read_ct=message.read_ct,
            handoff_count=message.handoff_count,
            queue_wait_ms=queue_wait_ms,
            issued_at=envelope.issued_at.astimezone(UTC).isoformat(),
            enqueued_at=message.enqueued_at.astimezone(UTC).isoformat(),
            started_at=started_at.astimezone(UTC).isoformat(),
        ).info(
            "queue.message.started queue_wait_ms={} attempt={} read_ct={} handoff_count={}",
            queue_wait_ms,
            envelope.attempt,
            message.read_ct,
            message.handoff_count,
        )

    @staticmethod
    def _target_label(envelope: QueueMessage) -> str:
        if isinstance(envelope, MessageEnvelope):
            if envelope.video_ids:
                return ",".join(str(video_id) for video_id in envelope.video_ids)
            if envelope.project_id is not None:
                return str(envelope.project_id)
        video_id = getattr(envelope, "video_id", None)
        if video_id is not None:
            return str(video_id)
        return "-"

    @staticmethod
    def _parse_message_id(receipt_handle: str) -> int:
        try:
            return int(receipt_handle)
        except ValueError as error:
            raise MessageDispatchError(
                "Stage messages require a numeric PGMQ message id"
            ) from error

    @staticmethod
    def _failure_code(error: Exception) -> str:
        return stage_failure_code(error)
