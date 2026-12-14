from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

WorkStatus = Literal[
    "READY", "DISPATCHED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"
]
RunStatus = Literal["RUNNING", "COMPLETED", "FAILED", "SUPERSEDED", "CANCELLED"]


@dataclass(frozen=True, slots=True)
class WorkTimestamps:
    ready_at: datetime | None
    dispatched_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    failed_at: datetime | None
    cancelled_at: datetime | None


@dataclass(frozen=True, slots=True)
class PipelineRunRecord:
    id: UUID
    video_id: UUID
    pipeline_version: str
    status: RunStatus
    is_active: bool
    normalization_status: WorkStatus
    normalization_attempt_count: int
    normalization_message_id: int | None
    normalization_completed: bool
    transcript_completed: bool
    assembly_completed: bool
    total_part_count: int | None
    next_part_index: int
    next_chunk_index: int
    pending_words: list[dict[str, object]]
    chunk_buffer: list[dict[str, object]]
    failure_code: str | None
    normalization_timestamps: WorkTimestamps
    created_at: datetime
    updated_at: datetime
