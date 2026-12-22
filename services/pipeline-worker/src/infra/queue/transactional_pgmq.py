import json
from collections.abc import Mapping, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TransactionalPGMQPublisher:
    async def send(
        self,
        session: AsyncSession,
        queue_name: str,
        payload: Mapping[str, object],
    ) -> int:
        result = await session.execute(
            text("SELECT pgmq.send(:queue_name, CAST(:payload AS jsonb))"),
            {
                "queue_name": queue_name,
                "payload": json.dumps(payload),
            },
        )
        return int(result.scalar_one())

    async def send_batch(
        self,
        session: AsyncSession,
        queue_name: str,
        payloads: Sequence[Mapping[str, object]],
    ) -> list[int]:
        result = await session.execute(
            text("""
                SELECT * FROM pgmq.send_batch(
                    :queue_name,
                    ARRAY(SELECT payload FROM jsonb_array_elements(CAST(:payloads AS jsonb))
                          WITH ORDINALITY AS items(payload, position) ORDER BY position)
                )
            """),
            {"queue_name": queue_name, "payloads": json.dumps(payloads)},
        )
        return [int(value) for value in result.scalars()]
