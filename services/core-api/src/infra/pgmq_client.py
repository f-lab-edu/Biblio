import json
from collections.abc import Sequence
from typing import Any

import asyncpg
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from src.infra.broker import BrokerClient, BrokerPublishError, PublishableMessage

# jsonb 배열 하나를 순서대로 풀어 jsonb[]로 만든 뒤 한 번의 pgmq.send_batch 호출로 넣는다.
SEND_BATCH_SQL = text(
    "SELECT * FROM pgmq.send_batch("
    ":queue_name, "
    "ARRAY(SELECT batch.message FROM jsonb_array_elements(CAST(:messages AS jsonb)) "
    "WITH ORDINALITY AS batch(message, position) ORDER BY batch.position))"
)


class PGMQBrokerClient(BrokerClient):
    def __init__(self, connection: Any | None = None, *, session_factory: Any | None = None) -> None:
        self._connection = connection
        self._session_factory = session_factory

    async def publish(self, message: PublishableMessage) -> int | None:
        if self._session_factory is not None:
            try:
                async with self._session_factory.begin() as session:
                    [message_id] = await self.publish_batch_in_session(session, [message])
                    return message_id
            except SQLAlchemyError as exc:
                raise BrokerPublishError("Failed to commit PGMQ delivery.") from exc
        if self._connection is None:
            raise ValueError("Pass an open connection or use publish_batch_in_session")
        try:
            message_id = await self._connection.fetchval(
                "SELECT pgmq.send(queue_name => $1, msg => $2::jsonb)",
                message.queue_name or message.message_type,
                json.dumps(message.to_payload()),
            )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
            raise BrokerPublishError("Failed to publish message to PGMQ.") from exc
        if message_id is None:
            raise BrokerPublishError("PGMQ did not return a message id.")
        return int(message_id)

    async def publish_batch_in_session(
        self,
        session: Any,
        messages: Sequence[PublishableMessage],
    ) -> list[int | None]:
        """호출자의 SQLAlchemy 세션 트랜잭션 안에서 큐별로 pgmq.send_batch를 한 번씩 호출한다."""
        grouped: dict[str, list[int]] = {}
        for index, message in enumerate(messages):
            grouped.setdefault(message.queue_name or message.message_type, []).append(index)
        message_ids: list[int | None] = [None] * len(messages)
        for queue_name, indices in grouped.items():
            payloads = [messages[index].to_payload() for index in indices]
            receipts = await _send_batch(session, queue_name, payloads)
            if len(receipts) != len(indices):
                raise BrokerPublishError("PGMQ returned an unexpected number of message ids.")
            for index, receipt in zip(indices, receipts, strict=True):
                message_ids[index] = receipt
        return message_ids


async def _send_batch(
    session: Any,
    queue_name: str,
    payloads: list[dict[str, object]],
) -> list[int]:
    try:
        result = await session.execute(
            SEND_BATCH_SQL,
            {"queue_name": queue_name, "messages": json.dumps(payloads)},
        )
    except SQLAlchemyError as exc:
        raise BrokerPublishError("Failed to publish message batch to PGMQ.") from exc
    return [int(message_id) for message_id in result.scalars().all()]
