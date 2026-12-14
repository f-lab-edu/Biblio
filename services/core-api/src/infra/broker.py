import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Protocol
from uuid import UUID

VideoMessageType = Literal["PREPROCESS_REQUEST", "DELETE_REQUEST", "PROJECT_DELETE_REQUEST"]
ControlMessageType = Literal["TRAINING_REQUEST", "ROLLBACK_REQUEST"]
MessageType = VideoMessageType | ControlMessageType


class BrokerPublishError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class BrokerMessage:
    message_type: VideoMessageType
    trace_id: UUID
    video_ids: list[UUID] | None = None
    project_id: UUID | None = None
    attempt: int = 1
    payload_version: str = "v2"
    issued_at: datetime | None = None
    queue_name: str | None = None

    def to_payload(self) -> dict[str, object]:
        issued_at = self.issued_at or datetime.now(timezone.utc)
        payload: dict[str, object] = {
            "message_type": self.message_type,
            "payload_version": self.payload_version,
            "trace_id": str(self.trace_id),
            "attempt": self.attempt,
            "issued_at": issued_at.isoformat(),
        }
        if self.video_ids is not None:
            payload["video_ids"] = [str(video_id) for video_id in self.video_ids]
        if self.project_id is not None:
            payload["project_id"] = str(self.project_id)
        return payload


@dataclass(frozen=True, slots=True)
class ControlBrokerMessage:
    message_type: ControlMessageType
    trace_id: UUID
    attempt: int = 1
    payload_version: str = "v1"
    issued_at: datetime | None = None
    queue_name: str | None = None
    expected_active_model_version: str | None = None
    expected_switched_at: datetime | None = None

    def to_payload(self) -> dict[str, object]:
        issued_at = self.issued_at or datetime.now(timezone.utc)
        payload: dict[str, object] = {
            "message_type": self.message_type,
            "payload_version": self.payload_version,
            "trace_id": str(self.trace_id),
            "attempt": self.attempt,
            "issued_at": issued_at.isoformat(),
        }
        if self.expected_active_model_version is not None:
            payload["expected_active_model_version"] = self.expected_active_model_version
        if self.expected_switched_at is not None:
            payload["expected_switched_at"] = self.expected_switched_at.isoformat()
        return payload


class PublishableMessage(Protocol):
    message_type: MessageType
    queue_name: str | None

    def to_payload(self) -> dict[str, object]: ...


def build_message(
    message_type: VideoMessageType,
    *,
    video_ids: list[UUID] | None = None,
    project_id: UUID | None = None,
    trace_id: UUID,
    attempt: int = 1,
    issued_at: datetime | None = None,
) -> BrokerMessage:
    return BrokerMessage(
        message_type=message_type,
        trace_id=trace_id,
        video_ids=video_ids,
        project_id=project_id,
        attempt=attempt,
        issued_at=issued_at,
    )


def build_control_message(
    message_type: ControlMessageType,
    *,
    trace_id: UUID,
    attempt: int = 1,
    issued_at: datetime | None = None,
    queue_name: str | None = None,
    expected_active_model_version: str | None = None,
    expected_switched_at: datetime | None = None,
) -> ControlBrokerMessage:
    return ControlBrokerMessage(
        message_type=message_type,
        trace_id=trace_id,
        attempt=attempt,
        issued_at=issued_at,
        queue_name=queue_name,
        expected_active_model_version=expected_active_model_version,
        expected_switched_at=expected_switched_at,
    )


class BrokerClient(ABC):
    @abstractmethod
    async def publish(self, message: PublishableMessage) -> int | None:
        raise NotImplementedError

    async def publish_batch_in_session(
        self,
        session: Any,
        messages: Sequence[PublishableMessage],
    ) -> list[int | None]:
        """호출자의 DB 트랜잭션 안에서 메시지 묶음을 발행한다.

        기본 구현은 DB 트랜잭션에 참여하지 못하는 브로커(in-memory 테스트 더블 등)용으로
        session을 쓰지 않고 하나씩 publish한다. 이 경우 커밋 실패 시 발행 취소는 보장되지 않는다.
        DB와 같은 트랜잭션으로 묶어야 하는 브로커는 이 메서드를 재정의한다.
        """
        del session
        return [await self.publish(message) for message in messages]

    async def publish_with_retry(
        self,
        message: PublishableMessage,
        *,
        max_attempts: int = 3,
        retry_delay_seconds: float = 0.0,
    ) -> int | None:
        last_error: BrokerPublishError | None = None

        for attempt_number in range(1, max_attempts + 1):
            try:
                return await self.publish(message)
            except BrokerPublishError as exc:
                last_error = exc
                if attempt_number == max_attempts:
                    break
                if retry_delay_seconds > 0:
                    await asyncio.sleep(retry_delay_seconds)

        if last_error is None:
            raise BrokerPublishError("Publish retry loop exited without a result.")
        raise last_error
