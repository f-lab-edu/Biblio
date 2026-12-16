"""영상 상태 변경과 같은 DB 트랜잭션 안에서 영상 메시지를 발행한다.

발행은 SAVEPOINT 안에서 시도한다. 발행 SQL이 실패해도 바깥 트랜잭션은 살아 있어
같은 트랜잭션에서 재시도할 수 있고, 최종 실패 시 호출자가 트랜잭션 전체를 버리면
상태 변경과 메시지가 함께 사라진다.
"""

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from src.common.logging import error as log_error
from src.common.logging import info as log_info
from src.common.logging import warning as log_warning
from src.infra.broker import BrokerClient, BrokerMessage, BrokerPublishError
from src.middlewares.error_handler import ApiError

MAX_PUBLISH_ATTEMPTS = 3


async def publish_video_messages_in_session(
    session: Any,
    broker_client: BrokerClient,
    messages: Sequence[BrokerMessage],
) -> None:
    if not messages:
        return
    for attempt in range(1, MAX_PUBLISH_ATTEMPTS + 1):
        deliveries = messages if attempt == 1 else [replace(message, attempt=attempt) for message in messages]
        try:
            async with session.begin_nested():
                await broker_client.publish_batch_in_session(session, deliveries)
        except BrokerPublishError as exc:
            if attempt == MAX_PUBLISH_ATTEMPTS:
                _log_messages("mq.publish.failed", deliveries, log_error)
                raise ApiError("Message broker publish failed after retries.") from exc
            _log_messages("mq.publish.retry", deliveries, log_warning)
            continue
        _log_messages("mq.publish.succeeded", deliveries, log_info)
        return


def _log_messages(event: str, messages: Sequence[BrokerMessage], log_function: Any) -> None:
    first = messages[0]
    fields = {"message_type": first.message_type, "attempt": first.attempt}
    if len(messages) > 1:
        fields["batch_size"] = len(messages)
    else:
        fields["trace_id"] = str(first.trace_id)
        if first.video_ids:
            fields["video_id"] = ",".join(map(str, first.video_ids))
        if first.project_id:
            fields["project_id"] = str(first.project_id)
    log_function(event, **fields)
