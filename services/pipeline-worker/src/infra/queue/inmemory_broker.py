from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.queue.broker import BrokerClient, BrokerMessage


class InMemoryBrokerClient(BrokerClient):
    def __init__(self) -> None:
        self._queues: dict[str, list[BrokerMessage]] = defaultdict(list)
        self.acked_receipts: list[str] = []
        self._next_message_id = 1
        self._visible_after: dict[str, float] = {}

    async def enqueue(self, queue_name: str, payload: dict) -> None:
        await self.send(None, queue_name, payload)

    async def send(
        self,
        session: AsyncSession | None,
        queue_name: str,
        payload: dict[str, object],
    ) -> int:
        del session
        message_id = self._next_message_id
        self._next_message_id += 1
        self._queues[queue_name].append(
            BrokerMessage(
                receipt_handle=str(message_id),
                payload=dict(payload),
                enqueued_at=datetime.now(UTC),
                read_ct=1,
            )
        )
        return message_id

    async def send_batch(
        self, session: AsyncSession, queue_name: str, payloads: list[dict[str, object]],
    ) -> list[int]:
        return [await self.send(session, queue_name, payload) for payload in payloads]

    async def consume(self, queue_name: str, *, limit: int = 1) -> list[BrokerMessage]:
        now = monotonic()
        messages = []
        pending = []
        for message in self._queues[queue_name]:
            if len(messages) < limit and self._visible_after.get(message.receipt_handle, 0) <= now:
                self._visible_after.pop(message.receipt_handle, None)
                messages.append(message)
            else:
                pending.append(message)
        self._queues[queue_name] = pending
        return messages

    async def retry(self, queue_name: str, message: BrokerMessage, delay_sec: int) -> None:
        self._visible_after[message.receipt_handle] = monotonic() + delay_sec
        self._queues[queue_name].append(replace(message, read_ct=message.read_ct + 1))

    async def ack(self, queue_name: str, receipt_handle: str) -> None:
        self.acked_receipts.append(f"{queue_name}:{receipt_handle}")

    def pending_count(self, queue_name: str) -> int:
        return len(self._queues[queue_name])
