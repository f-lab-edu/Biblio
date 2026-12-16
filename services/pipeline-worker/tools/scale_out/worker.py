"""Run the production bootstrap with local media, STT, Vision and vector adapters."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from loguru import logger

from src.config.settings import Settings
from src.infra.ai.embedding_client import EmbeddingBatchResult
from src.infra.ai.google_stt_adapter import STTTranscriptionResult, TranscriptWordDTO
from src.infra.storage.client import MediaInput
from tools.contention import replay
from .safety import OUT, offline, service_url


def checked(path):
    path = path.resolve()
    if not path.is_relative_to(OUT):
        raise RuntimeError(f"Unexpected path {path}")
    return path


class OfflineReplay(replay.Replay):
    def __init__(self, folder, scenario):
        super().__init__(folder, scenario)
        self.short = scenario != "replay"

    def record(self, operation, key, **details):
        if operation not in {"start", "end", "worker", "call", "return", "skip"}:
            return
        super().record(operation, key, pid=os.getpid(), **details)

    def create_media_input(self, storage_path, **kwargs):
        if self.scenario == "ffmpeg":
            return MediaInput(url=str(self.folder / "source.mp4"), generation="1")
        return super().create_media_input(storage_path, **kwargs)

    def probe_duration_ms(self, input_file):
        return 1000 if self.short else super().probe_duration_ms(input_file)

    def extract_audio_part(self, input_file, output_file, **kwargs):
        if self.short:
            checked(output_file).write_bytes(b"audio")
        else:
            super().extract_audio_part(input_file, output_file, **kwargs)

    def extract_frame_candidate(self, input_file, output_file, **kwargs):
        if self.short:
            checked(output_file).write_bytes(b"frame")
        else:
            super().extract_frame_candidate(input_file, output_file, **kwargs)

    async def download(self, url, destination):
        if url != "https://youtu.be/offline":
            raise RuntimeError("Unexpected external media")
        await asyncio.to_thread(checked(destination).write_bytes, b"local source")

    async def transcribe(self, *, audio_uri, **kwargs):
        message = replay.CURRENT.get().message
        await self.delay("stt", f"{message.video_id}/{message.part_index}", 46)
        if self.short:
            return STTTranscriptionResult([], "chirp_3", [TranscriptWordDTO("테스트.", 1, 700)])
        source = self.mapping[str(message.video_id)]
        part = replay.load_part(self.sources[source], source, message.part_index)
        return STTTranscriptionResult(list(part.segments), part.stt_model_version, list(part.words))

    async def extract_caption(self, keyframe_path, *, trace_id):
        await self.delay("vision", replay.CURRENT.get().message.chunk_work_id, 1.8)
        return "재생 화면"

    async def embed_texts(self, texts, *, trace_id, model_version):
        await self.delay("embed", replay.CURRENT.get().message.batch_id, .3)
        return EmbeddingBatchResult([[.1] * 768 for _ in texts], model_version)

    async def delay(self, stage, key, seconds):
        self.record("call", key, stage=stage)
        try:
            await self._pause_victim(stage)
            await asyncio.sleep(.03 if self.short else seconds / replay.SPEED)
        finally:
            self.record("return", key, stage=stage)

    async def _pause_victim(self, stage):
        trigger = self.folder / ("inject-" + stage)
        if not trigger.exists():
            return
        try:
            trigger.unlink()
        except FileNotFoundError:
            return
        context = replay.CURRENT.get()
        marker = self.folder / "victim.json"
        pending = marker.with_suffix(".pending")
        pending.write_text(json.dumps(dict(pid=os.getpid(), key=str(context.message_id),
                                           stage=context.queue_name, target=stage, at=time.monotonic())))
        pending.replace(marker)
        await asyncio.sleep(3)

    def install(self):
        ffmpeg = replay.bootstrap.FFmpegClient
        super().install()
        if self.scenario == "ffmpeg":
            replay.bootstrap.FFmpegClient = ffmpeg
        dispatch = replay.bootstrap.PipelineWorkerConsumer._dispatch
        claim = replay.bootstrap.PipelineWorkerConsumer._claim_stage_message

        async def track_skips(consumer, context):
            decision = await claim(consumer, context)
            if not decision.should_execute:
                details = {"stage": context.queue_name, "reason": decision.reason}
                if (read_ct := getattr(context, "read_count", None)) is not None:
                    details["read_ct"] = int(read_ct)
                if (handoff_count := getattr(context, "handoff_count", None)) is not None:
                    details["handoff_count"] = int(handoff_count)
                self.record("skip", context.message_id, **details)
            return decision

        async def track(consumer, message, handler_input):
            stage = message.message_type.value
            key = str(getattr(handler_input, "message_id", message.trace_id))
            details = {"stage": stage, "trace": str(message.trace_id)}
            if (attempt := getattr(message, "attempt", None)) is not None:
                details["attempt"] = int(attempt)
            if (read_ct := getattr(handler_input, "read_count", None)) is not None:
                details["read_ct"] = int(read_ct)
            if (handoff_count := getattr(handler_input, "handoff_count", None)) is not None:
                details["handoff_count"] = int(handoff_count)
            self.record("start", key, **details)
            outcome = "exception"
            try:
                result = await dispatch(consumer, message, handler_input)
                outcome = getattr(result, "outcome", "SUCCEEDED")
                if stage in replay.bootstrap.STAGE_QUEUE_NAMES:
                    await self._pause_victim("after-" + stage)
                return result
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            finally:
                self.record("end", key, stage=stage, outcome=outcome)

        replay.bootstrap.PipelineWorkerConsumer._dispatch = track
        replay.bootstrap.PipelineWorkerConsumer._claim_stage_message = track_skips


def benchmark_settings(config):
    allowed = {
        "worker_queues", "worker_db_budget", "worker_pool_size", "worker_local_concurrency",
        "preprocess_concurrency", "normalization_concurrency", "stt_part_concurrency",
        "assembly_concurrency", "enrichment_concurrency", "embedding_concurrency",
        "embedding_batch_size", "frame_extraction_concurrency", "poll_interval_sec",
    }
    if set(config) - allowed:
        raise ValueError(f"Unsupported benchmark settings: {set(config) - allowed}")
    values = replay.settings().model_dump(by_alias=True)
    values.update({Settings.model_fields[key].alias: value for key, value in config.items()})
    values["DATABASE_URL"] = service_url("orm")
    values["WORKER_OWNER_DATABASE_URL"] = service_url("owner")
    settings = Settings(_env_file=None, **values)
    if (settings.audio_part_duration_sec, settings.audio_part_overlap_sec) != (300, 5):
        raise RuntimeError("Replay requires 300-second audio parts with 5-second overlap")
    return settings


async def main():
    offline()
    folder = checked(Path(sys.argv[1]))
    original = replay.checked
    replay.checked = lambda path: original(path) if path.is_relative_to(replay.ART) else checked(path)
    adapter = OfflineReplay(folder, sys.argv[2])
    logger.remove()
    logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)
    adapter.install()
    settings = benchmark_settings(json.loads(sys.argv[3]))
    with tempfile.TemporaryDirectory(dir=folder / "workdirs") as tmp:
        tempfile.tempdir = tmp
        adapter.record("worker", os.getpid())
        await replay.bootstrap.create_production_bootstrap(settings)


if __name__ == "__main__":
    asyncio.run(main())
