"""외부 네트워크 없이 저장된 STT와 평가셋 중앙값으로 실행한다."""

import asyncio
import json
import os
import signal
import sys
import time
from collections import Counter
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from loguru import logger

from src import bootstrap
from src.config.settings import Settings
from src.infra.ai.embedding_client import EmbeddingBatchResult
from src.infra.ai.google_stt_adapter import STTTranscriptionResult, TranscriptSegmentDTO
from src.infra.ai.vision_adapter import MockVisionAdapter
from src.infra.storage.client import MediaInput
from src.services.transcription_artifact import TranscriptionArtifact

ROOT = Path("/home/artyom9/project/Biblio-pipeline")
ART = ROOT / "artifacts/load-tests/2026-12-pipeline-contention"
DATABASE = "postgresql://postgres:bench@localhost:55800/app"
SPEED = 10
CURRENT = ContextVar("stage_context")


def checked(path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(ART) or "overnight" in resolved.parts:
        raise ValueError(f"허용하지 않은 경로 {resolved}")
    return resolved


def require_offline() -> None:
    required = {
        "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent",
        "CLOUDSDK_CONFIG": "/nonexistent",
        "AUDIO_PART_DURATION_SEC": "300",
        "AUDIO_PART_OVERLAP_SEC": "5",
    }
    if any(os.environ.get(k) != v for k, v in required.items()):
        raise RuntimeError("인증 차단과 조각 설정을 확인하세요.")
    checked(Path(os.environ["TMPDIR"]))
    if Path.cwd() != ROOT / "services/pipeline-worker" or ART.resolve() != ART:
        raise RuntimeError("실험 전용 작업 경로가 아닙니다.")
    sys.addaudithook(_local_database_only)


def _local_database_only(event, args):
    if event == "socket.connect":
        address = args[1]
        if address[0] not in {"127.0.0.1", "::1"} or address[1] != 55800:
            raise RuntimeError("실험 DB 외 연결을 차단했습니다.")


def settings() -> Settings:
    return Settings(
        _env_file=None,
        BROKER_TYPE="pgmq",
        DATABASE_URL=DATABASE.replace("postgresql:", "postgresql+asyncpg:"),
        GCP_PROJECT_ID="offline",
        GCS_VIDEO_BUCKET_NAME="offline",
        EMBEDDING_API_URL="https://offline.invalid",
        EMBEDDING_MODEL_VERSION="offline",
        STT_MODEL_VERSION="chirp_3",
        NORMALIZATION_CONCURRENCY=1,
        STT_PART_CONCURRENCY=8,
        ENRICHMENT_CONCURRENCY=4,
        EMBEDDING_CONCURRENCY=1,
        QUEUE_VISIBILITY_TIMEOUT_SEC=12,
        STALE_PROCESSING_RECLAIM_SEC=10,
        NORMALIZATION_QUEUE_VISIBILITY_TIMEOUT_SEC=12,
        MAX_AUDIO_DURATION_SEC=10,
        TRANSCRIPTION_QUEUE_VISIBILITY_TIMEOUT_SEC=12,
        STT_SUBMIT_TIMEOUT_SEC=1,
        STT_OPERATION_TIMEOUT_SEC=10,
        ENRICHMENT_QUEUE_VISIBILITY_TIMEOUT_SEC=5,
        VISION_TIMEOUT_SEC=4,
        EMBEDDING_QUEUE_VISIBILITY_TIMEOUT_SEC=5,
        EMBEDDING_TIMEOUT_SEC=4,
        RECOVERY_SCAN_INTERVAL_SEC=1,
        POLL_INTERVAL_SEC=0.1,
        STAGE_MAX_DELIVERY_ATTEMPTS=3,
    )


def load_sources() -> dict:
    index = json.loads(checked(ART / "stt-replay-index.json").read_text())
    sources = {v["source_video_id"]: v for v in index["videos"]}
    if (index["audio_part_duration_sec"], index["audio_part_overlap_sec"]) != (300, 5):
        raise ValueError("조각 설정 불일치")
    if len(sources) != 26 or sum(len(v["parts"]) for v in sources.values()) != 128:
        raise ValueError("재생 목록 누락")
    for source_id, video in sources.items():
        for index in range(video["part_count"]):
            load_part(video, source_id, index)
    return sources


def load_part(video, source_id: str, index: int) -> TranscriptionArtifact:
    path = checked(ART / video["parts"][index])
    if not path.is_relative_to(ART / "stt-replay" / source_id):
        raise ValueError("원본 영상 ID 불일치")
    part = TranscriptionArtifact.from_bytes(path.read_bytes())
    if (
        part.part_index != index or part.stt_model_version != "chirp_3"
        or part.start_ms != max(0, index * 300_000 - 5000)
        or part.end_ms != min((index + 1) * 300_000, video["duration_ms"])
    ):
        raise ValueError(f"재생 결과 불일치 {source_id} {index}")
    return part


class Replay(MockVisionAdapter):
    def __init__(self, folder: Path, scenario: str):
        super().__init__()
        self.folder = checked(folder)
        self.scenario = scenario
        self.mapping = json.loads(checked(folder / "videos.json").read_text())
        self.sources = load_sources()
        self.target = next(iter(self.mapping))
        self.attempts = Counter()

    def record(self, operation, key, **details):
        event = dict(t=time.monotonic(), op=operation, key=str(key), **details)
        with checked(self.folder / "events.jsonl").open("a") as output:
            output.write(json.dumps(event) + "\n")

    def create_media_input(self, storage_path, **_):
        return MediaInput(url=storage_path, generation="1")

    def probe_duration_ms(self, input_file):
        self.record("probe", input_file)
        self.attempts[input_file] += 1
        if input_file == self.target and self.scenario in {"retry", "exhaust"}:
            if self.scenario == "exhaust" or self.attempts[input_file] <= 2:
                raise RuntimeError("media command timed out")
        return self.sources[self.mapping[input_file]]["duration_ms"]

    def extract_audio_part(self, input_file, output_file, **_):
        count = self.sources[self.mapping[input_file]]["part_count"]
        time.sleep((25.5 - 9.6) / count / SPEED)
        checked(output_file).write_bytes(b"audio")

    def extract_frame_candidate(self, input_file, output_file, **_):
        duration = self.sources[self.mapping[input_file]]["duration_ms"]
        frames = max(1, (duration + 29_999) // 60_000)
        time.sleep(9.6 / ((frames + 1) // 2) / SPEED)
        checked(output_file).write_bytes(b"frame")

    def object_uri(self, storage_path):
        return storage_path

    def _object(self, storage_path):
        return checked(self.folder / "objects" / storage_path)

    async def object_exists(self, storage_path):
        self.record("exists", storage_path)
        return self._object(storage_path).is_file()

    async def upload_object(self, source, storage_path):
        self.record("put", storage_path)
        path = self._object(storage_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        stage = checked(path.with_name(str(uuid4())))
        stage.write_bytes(checked(source).read_bytes())
        stage.replace(path)

    async def upload_object_if_absent(self, source, storage_path):
        self.record("create", storage_path)
        path = self._object(storage_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(checked(source), path)
        except FileExistsError:
            return False
        return True

    async def download_object(self, storage_path, destination):
        self.record("get", storage_path)
        checked(destination).write_bytes(self._object(storage_path).read_bytes())

    async def delete_object(self, storage_path):
        self.record("delete", storage_path)
        self._object(storage_path).unlink(missing_ok=True)

    async def delete_objects(self, storage_paths):
        for path in storage_paths:
            await self.delete_object(path)

    async def transcribe(self, *, audio_uri, **_):
        message = CURRENT.get().message
        source_id = self.mapping[str(message.video_id)]
        part = load_part(self.sources[source_id], source_id, message.part_index)
        self.record("stt", f"{source_id}/{part.part_index}", audio=audio_uri)
        await asyncio.sleep(46 / SPEED)
        segments = list(part.segments)
        if self.scenario == "permanent" and str(message.video_id) == self.target and not part.part_index:
            segments = [TranscriptSegmentDTO("invalid", 100, 10)]
        return STTTranscriptionResult(segments, part.stt_model_version, list(part.words))

    async def extract_caption(self, keyframe_path, *, trace_id):
        self.record("vision", CURRENT.get().message.chunk_work_id)
        await asyncio.sleep(1.8 / SPEED)
        return "재생 화면"

    async def embed_texts(self, texts, *, trace_id, model_version):
        self.record("embed", CURRENT.get().message.batch_id, size=len(texts))
        await asyncio.sleep(0.3 / SPEED)
        return EmbeddingBatchResult([[0.1] * 768 for _ in texts], model_version)

    def install(self):
        from google.cloud import storage

        storage.Client = lambda **_: None
        bootstrap.build_stt_callable = lambda **_: None
        for name in ("GCSStorageClient", "GoogleSTTAdapter", "GeminiVisionAdapter",
                     "EmbeddingClient", "FFmpegClient", "YtDlpYoutubeDownloader"):
            setattr(bootstrap, name, lambda **_: self)
        dispatch = bootstrap.PipelineWorkerConsumer._dispatch_stage_message

        async def track(consumer, message, context, **kwargs):
            token = CURRENT.set(context)
            try:
                return await dispatch(consumer, message, context, **kwargs)
            finally:
                CURRENT.reset(token)

        bootstrap.PipelineWorkerConsumer._dispatch_stage_message = track
        if self.scenario == "last":
            self._install_kill_point()

    def _install_kill_point(self):
        advance = bootstrap.TranscriptAssemblyCoordinator.advance

        async def stop_before_assembly(coordinator, **kwargs):
            context = CURRENT.get(None)
            message = context.message if context else None
            if (isinstance(message, bootstrap.TranscribePartMessage)
                    and str(message.video_id) == self.target
                    and message.part_index == self.sources[self.mapping[self.target]]["part_count"] - 1):
                self.record("kill_after_commit", message.pipeline_run_id, index=message.part_index)
                os.kill(os.getpid(), signal.SIGKILL)
            return await advance(coordinator, **kwargs)

        bootstrap.TranscriptAssemblyCoordinator.advance = stop_before_assembly


async def main():
    require_offline()
    folder = checked(Path(sys.argv[1]))
    replay = Replay(folder, sys.argv[2])
    logger.remove()
    logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)
    replay.install()
    replay.record("worker", os.getpid())
    await bootstrap.create_production_bootstrap(settings())


if __name__ == "__main__":
    asyncio.run(main())
