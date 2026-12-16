from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from loguru import logger

from src.infra.ai.google_stt_adapter import (
    GoogleSTTAdapter,
    KeptRangeMs,
    STTOperationCheckpoint,
)
from src.infra.db.transcription_repository import (
    TranscriptionInput,
    TranscriptionRepository,
)
from src.infra.queue.consumer import StageDispatchContext, StageHandlerResult
from src.infra.storage.client import StorageClient
from src.schemas.messages import TranscribePartMessage
from src.services.transcription_artifact import (
    TranscriptionArtifact,
    transcription_result_path,
)
from src.services.normalization_service import planned_neighbor_boundaries_ms
from src.services.transcript_merge_service import ownership_range_ms
from src.services.stage_delivery import execute_stage
from src.telemetry.pipeline_events import work_log_context_from_message


class TranscriptionService:
    def __init__(
        self,
        *,
        repository: TranscriptionRepository,
        storage: StorageClient,
        stt: GoogleSTTAdapter,
        max_delivery_attempts: int,
        max_interrupted_handoffs: int | None = None,
        part_duration_ms: int | None = None,
        overlap_ms: int = 0,
    ) -> None:
        self._repository = repository
        self._storage = storage
        self._stt = stt
        self._max_delivery_attempts = max_delivery_attempts
        self._max_interrupted_handoffs = max_interrupted_handoffs
        self._part_duration_ms = part_duration_ms
        self._overlap_ms = overlap_ms

    async def execute(self, context: StageDispatchContext) -> StageHandlerResult:
        message = context.message
        if not isinstance(message, TranscribePartMessage):
            raise TypeError("TRANSCRIBE_PART handler received a different message type")
        return await execute_stage(
            context,
            max_delivery_attempts=self._max_delivery_attempts,
            max_interrupted_handoffs=self._max_interrupted_handoffs,
            execute=lambda: self._execute(context, message),
            fail=self._repository.fail,
        )

    async def _execute(
        self, context: StageDispatchContext, message: TranscribePartMessage,
    ) -> StageHandlerResult:
        log = logger.bind(
            log_schema_version=2,
            **work_log_context_from_message(
                message,
                message_id=context.message_id,
                read_ct=context.read_count,
            ).fields(),
        )
        input_record = await self._repository.load_input(
            message,
            message_id=context.message_id,
        )
        if input_record is None:
            log.info("transcription.skipped reason=stale_after_claim")
            return StageHandlerResult("SKIPPED", reason="stale_after_claim")

        result_ref = transcription_result_path(
            message.video_id,
            message.pipeline_run_id,
            message.part_index,
        )
        with TemporaryDirectory(prefix="biblio-transcription-") as directory:
            artifact_path = Path(directory) / "result.json"
            artifact, reused = await self._load_or_transcribe(
                message,
                message_id=context.message_id,
                input_record=input_record,
                result_ref=result_ref,
                artifact_path=artifact_path,
                log=log,
            )
            decision = await self._repository.complete(
                message,
                message_id=context.message_id,
                result_ref=result_ref,
                artifact=artifact,
            )
        if decision.accepted:
            log.bind(
                event_name="transcription.completed",
                result_json_bytes=len(artifact.to_bytes()),
                word_count=len(artifact.words),
                segment_count=len(artifact.segments),
                reused=reused,
            ).info("transcription.completed")
            return StageHandlerResult("SUCCEEDED", reused=reused)

        if decision.reason in {
            "video_not_found",
            "video_deleting",
            "inactive_pipeline_run",
            "work_not_found",
        }:
            await self._storage.delete_object(result_ref)
        if decision.reason == "video_deleting":
            await self._storage.delete_object(input_record.audio_gcs_path)
        log.bind(
            event_name="transcription.discarded",
            discard_reason=decision.reason,
            reused=reused,
        ).info("transcription.discarded")
        return StageHandlerResult("SKIPPED", reason=decision.reason)

    async def _load_or_transcribe(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        input_record: TranscriptionInput,
        result_ref: str,
        artifact_path: Path,
        log: Any,
    ) -> tuple[TranscriptionArtifact, bool]:
        if await self._storage.object_exists(result_ref):
            return await self._load_existing_artifact(
                message,
                input_record=input_record,
                result_ref=result_ref,
                artifact_path=artifact_path,
                log=log,
            )

        started_at = perf_counter()
        checkpoint = STTOperationCheckpoint(
            input_record.stt_operation_name,
            partial(self._save_stt_operation, message, message_id),
        )
        result = await self._stt.transcribe(
            audio_uri=self._storage.object_uri(input_record.audio_gcs_path),
            trace_id=str(message.trace_id),
            kept_range_ms=self._kept_range_ms(message.part_index, input_record),
            checkpoint=checkpoint,
        )
        artifact = TranscriptionArtifact.from_result(
            pipeline_run_id=message.pipeline_run_id,
            audio_part_id=message.audio_part_id,
            part_index=message.part_index,
            start_ms=input_record.start_ms,
            end_ms=input_record.end_ms,
            result=result,
        )
        artifact_path.write_bytes(artifact.to_bytes())
        created = await self._storage.upload_object_if_absent(
            artifact_path,
            result_ref,
        )
        if not created:
            return await self._load_existing_artifact(
                message,
                input_record=input_record,
                result_ref=result_ref,
                artifact_path=artifact_path,
                log=log,
            )
        log.bind(
            event_name="transcription.result.uploaded",
            stt_handler_ms=(perf_counter() - started_at) * 1000,
            result_json_bytes=artifact_path.stat().st_size,
            word_count=len(artifact.words),
            segment_count=len(artifact.segments),
        ).info("transcription.result.uploaded")
        return artifact, False

    async def _save_stt_operation(
        self, message: TranscribePartMessage, message_id: int,
        expected: str | None, operation_name: str | None,
    ) -> None:
        await self._repository.save_stt_operation(
            message, message_id=message_id, expected=expected, operation_name=operation_name,
        )

    def _kept_range_ms(
        self,
        part_index: int,
        input_record: TranscriptionInput,
    ) -> KeptRangeMs | None:
        """Return the part-relative range this part keeps after merging, if known."""
        if self._part_duration_ms is None:
            return None
        previous_end_ms, next_start_ms = planned_neighbor_boundaries_ms(
            part_index=part_index,
            end_ms=input_record.end_ms,
            part_duration_ms=self._part_duration_ms,
            overlap_ms=self._overlap_ms,
        )
        lower_ms, upper_ms = ownership_range_ms(
            start_ms=input_record.start_ms,
            end_ms=input_record.end_ms,
            previous_end_ms=previous_end_ms,
            next_start_ms=next_start_ms,
        )
        return lower_ms - input_record.start_ms, upper_ms - input_record.start_ms

    async def _load_existing_artifact(
        self,
        message: TranscribePartMessage,
        *,
        input_record: TranscriptionInput,
        result_ref: str,
        artifact_path: Path,
        log: Any,
    ) -> tuple[TranscriptionArtifact, bool]:
        await self._storage.download_object(result_ref, artifact_path)
        artifact = TranscriptionArtifact.from_bytes(artifact_path.read_bytes())
        if not artifact.matches(
            pipeline_run_id=message.pipeline_run_id,
            audio_part_id=message.audio_part_id,
            part_index=message.part_index,
            start_ms=input_record.start_ms,
            end_ms=input_record.end_ms,
            stt_model_version=message.stt_model_version,
        ):
            raise ValueError("Existing transcription artifact identity mismatch")
        log.bind(
            event_name="transcription.result.reused",
            result_json_bytes=artifact_path.stat().st_size,
        ).info("transcription.result.reused")
        return artifact, True
