from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(slots=True)
class BrokerMessage:
    receipt_handle: str
    payload: dict
    enqueued_at: datetime
    read_ct: int
    handoff_count: int = 0


class BrokerClient(Protocol):
    async def enqueue(self, queue_name: str, payload: dict) -> None: ...

    async def consume(self, queue_name: str, *, limit: int = 1) -> list[BrokerMessage]: ...

    async def retry(self, queue_name: str, message: BrokerMessage, delay_sec: int) -> None: ...

    async def ack(self, queue_name: str, receipt_handle: str) -> None: ...

    async def quarantine(self, queue_name: str, receipt_handle: str) -> None:
        # Brokers without a durable receipt store fall back to a plain acknowledgement.
        await self.ack(queue_name, receipt_handle)
