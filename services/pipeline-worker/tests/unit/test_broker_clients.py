from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.worker_session import WorkerCapacityError, WorkerSession


class _FakeConnection:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []
        self._rows = rows or []

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.fetched.append((query, args))
        return self._rows[0] if self._rows else None


class _FakePool:
    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection
        self.owner = 17

    def acquire(self) -> "_FakePool":
        return self

    async def __aenter__(self) -> _FakeConnection:
        return self._connection

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_inmemory_broker_round_trip() -> None:
    broker = InMemoryBrokerClient()
    await broker.enqueue("PREPROCESS_REQUEST", {"message_type": "PREPROCESS_REQUEST"})

    messages = await broker.consume("PREPROCESS_REQUEST")

    assert len(messages) == 1
    assert messages[0].enqueued_at.tzinfo is UTC
    assert messages[0].read_ct == 1
    await broker.ack("PREPROCESS_REQUEST", messages[0].receipt_handle)
    assert broker.acked_receipts == [f"PREPROCESS_REQUEST:{messages[0].receipt_handle}"]


@pytest.mark.asyncio
async def test_pgmq_rejects_unbounded_prefetch_and_unknown_queues() -> None:
    broker = PGMQBrokerClient(_FakePool(_FakeConnection()))
    with pytest.raises(ValueError):
        await broker.consume("PREPROCESS_REQUEST", limit=4)
    with pytest.raises(ValueError):
        await broker.consume("NOT_A_QUEUE")


@pytest.mark.asyncio
async def test_pgmq_consume_preserves_queue_metadata() -> None:
    enqueued_at = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
    connection = _FakeConnection(
        [
            {
                "msg_id": 42,
                "message": {"message_type": "PREPROCESS_REQUEST"},
                "enqueued_at": enqueued_at,
                "visible_at": enqueued_at,
                "read_ct": 3,
            }
        ]
    )
    broker = PGMQBrokerClient(_FakePool(connection))

    messages = await broker.consume("PREPROCESS_REQUEST")

    assert len(messages) == 1
    assert messages[0].receipt_handle == "42"
    assert messages[0].enqueued_at == enqueued_at
    assert messages[0].read_ct == 3


@pytest.mark.asyncio
async def test_owner_login_limit_fails_before_opening_the_worker_pool(monkeypatch):
    connect = AsyncMock(side_effect=asyncpg.TooManyConnectionsError("role limit"))
    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(WorkerCapacityError, match="owner session"):
        await WorkerSession.open("unused", {"EMBED_BATCH": 1}, db_budget=4, pool_size=3)
    connect.assert_awaited_once()
