import asyncio
import signal
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import pytest

from src.bootstrap import _serve
from src.config.settings import Settings
from src.infra.queue.consumer import PipelineWorkerConsumer, StageHandlerResult
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.schemas.messages import MessageType, TranscribePartMessage


QUEUE = MessageType.TRANSCRIBE_PART.value


class SlotBroker(InMemoryBrokerClient):
    def __init__(self) -> None:
        super().__init__()
        self.owned = None
        self.claimed = []
        self.ack_started = asyncio.Event()
        self.finish_ack = asyncio.Event()

    async def consume(self, queue_name, *, limit=1):
        if self.owned is not None:
            return []
        messages = await super().consume(queue_name, limit=limit)
        if messages:
            self.owned = messages[0].receipt_handle
            self.claimed.append(self.owned)
        return messages

    async def ack(self, queue_name, receipt_handle):
        self.ack_started.set()
        await self.finish_ack.wait()
        await super().ack(queue_name, receipt_handle)
        self.owned = None


class Owner:
    def __init__(self, broker: SlotBroker) -> None:
        self.broker = broker
        self.lost = asyncio.Event()
        self.release_calls = 0

    async def release_owned(self) -> int:
        await asyncio.sleep(0)
        assert self.broker.owned is None
        self.release_calls += 1
        return 0


class BlockingSTT:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.unblock = Event()
        self.active = 0
        self.peak = 0
        self.calls = []

    def recognize(self, receipt: int) -> None:
        self.calls.append(receipt)
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            assert self.unblock.wait(5)
        finally:
            self.active -= 1
            self.loop.call_soon_threadsafe(self.done.set)

    async def handle(self, context) -> StageHandlerResult:
        await asyncio.to_thread(self.recognize, context.message_id)
        return StageHandlerResult("SUCCEEDED")


@pytest.fixture
async def signal_handlers(monkeypatch):
    loop = asyncio.get_running_loop()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda signum, handler: handlers.update({signum: handler}))
    monkeypatch.setattr(loop, "remove_signal_handler", handlers.pop)
    return handlers


async def start_worker(grace_sec=2):
    broker = SlotBroker()
    for part_index in range(2):
        message = TranscribePartMessage(
            message_type=MessageType.TRANSCRIBE_PART, payload_version="v1", trace_id=uuid4(), attempt=1,
            pipeline_run_id=uuid4(), video_id=uuid4(), audio_part_id=uuid4(),
            part_index=part_index, stt_model_version="chirp_3", issued_at=datetime.now(UTC),
        )
        await broker.enqueue(QUEUE, message.model_dump(mode="json"))
    owner = Owner(broker)
    stt = BlockingSTT()
    consumer = PipelineWorkerConsumer({MessageType.TRANSCRIBE_PART: stt.handle})
    settings = Settings.model_construct(
        worker_queues=[MessageType.TRANSCRIBE_PART], stt_part_concurrency=1,
        worker_shutdown_grace_sec=grace_sec, poll_interval_sec=60,
    )
    worker = asyncio.create_task(_serve(settings, consumer, broker, owner, None))
    return worker, owner, broker, stt, consumer


async def cleanup(worker, stt):
    stt.unblock.set()
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    if stt.started.is_set():
        await asyncio.wait_for(stt.done.wait(), 2)


@pytest.mark.asyncio
async def test_signals_drain_blocking_provider_and_hold_only_slot_through_ack(signal_handlers):
    worker, owner, broker, stt, consumer = await start_worker()
    try:
        async with asyncio.timeout(3):
            await stt.started.wait()
            signal_handlers[signal.SIGTERM]()
            signal_handlers[signal.SIGINT]()
            assert not await consumer.run_once(broker, QUEUE)
            assert stt.active == 1
            assert broker.owned == "1" and owner.release_calls == 0

            stt.unblock.set()
            await broker.ack_started.wait()
            assert not await consumer.run_once(broker, QUEUE)
            assert broker.owned == "1" and owner.release_calls == 0

            broker.finish_ack.set()
            await worker
            assert broker.acked_receipts == [f"{QUEUE}:1"]
            assert broker.claimed == ["1"]
            assert owner.release_calls == 1 and broker.owned is None
            assert await consumer.run_once(broker, QUEUE)
            assert stt.calls == [1, 2] and stt.peak == 1
    finally:
        await cleanup(worker, stt)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionError, TimeoutError])
async def test_interrupted_drain_does_not_release_running_operation_as_graceful(signal_handlers, failure):
    worker, owner, broker, stt, _ = await start_worker(grace_sec=0.1 if failure is TimeoutError else 2)
    try:
        async with asyncio.timeout(3):
            await stt.started.wait()
            signal_handlers[signal.SIGTERM]()
            await asyncio.sleep(0)
            if failure is ConnectionError:
                owner.lost.set()
            with pytest.raises(failure, match="session lost|grace period expired"):
                await worker
            assert stt.active == 1
            assert broker.owned == "1"
            assert owner.release_calls == 0 and not broker.acked_receipts
    finally:
        await cleanup(worker, stt)
