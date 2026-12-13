"""GCS 평가셋 프레임과 Vertex AI로 전사 재생 후 보강·복구를 확인한다."""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import httpx
from google.cloud import storage
from loguru import logger

from src.config.settings import Settings
from src.infra.ai.embedding_client import EmbeddingClient
from src.infra.ai.gemini_vision_adapter import GeminiVisionAdapter, _build_endpoint
from src.infra.storage.gcs_client import GCSStorageClient
from src.services.normalization_service import plan_frame_candidates

from . import run
from .limited_vision import LimitedGeminiTransport
from .replay import (
    ART, CURRENT, DATABASE, ROOT, Replay, bootstrap, checked, load_sources, settings,
)

LIVE = ART / "live"
MODEL = "gemini-3.5-flash-lite"
EMBEDDING_URL = "http://127.0.0.1:8081"


def validate_environment():
    checked(Path(os.environ["TMPDIR"]))
    if Path.cwd() != ROOT / "services/pipeline-worker" or ART.resolve() != ART:
        raise ValueError("지정된 작업 경로가 아닙니다.")
    if (os.getenv("AUDIO_PART_DURATION_SEC"), os.getenv("AUDIO_PART_OVERLAP_SEC")) != ("300", "5"):
        raise ValueError("오디오 설정 불일치")
    if os.getenv("STORAGE_EMULATOR_HOST") or os.getenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN"):
        raise ValueError("기본 Google Cloud 주소만 허용합니다.")
    if not os.getenv("LIVE_EMBEDDING_MODEL", "").strip():
        raise ValueError("임베딩 서버의 실제 모델 버전이 필요합니다.")
    if not os.getenv("GCP_PROJECT_ID") or not os.getenv("GCS_VIDEO_BUCKET_NAME"):
        raise ValueError("실험용 프로젝트와 버킷을 지정하세요.")


def prefix(folder: Path) -> str:
    if checked(folder).parent != LIVE:
        raise ValueError("실험 전용 경로가 아닙니다.")
    return f"pipeline-contention-check/{UUID(folder.name)}/"


def source_prefix(source_id, source):
    part = Path(source["parts"][0])
    return f"artifacts/{UUID(source_id)}/pipeline-runs/{UUID(part.parents[1].name)}/"


def open_bucket(folder):
    client = storage.Client(project=os.environ["GCP_PROJECT_ID"])

    def record_response(response, **_):
        event = dict(method=response.request.method, status=response.status_code)
        with checked(folder / "gcs.jsonl").open("a") as stream:
            stream.write(json.dumps(event) + "\n")

    client._http.hooks["response"].append(record_response)
    return client.bucket(os.environ["GCS_VIDEO_BUCKET_NAME"])


def check_frames(bucket, sources):
    for source_id, source in sources.items():
        original = source_prefix(source_id, source)
        frames = plan_frame_candidates(
            video_id=UUID(source_id),
            pipeline_run_id=UUID(Path(original).name),
            duration_ms=source["duration_ms"],
            interval_ms=settings().frame_candidate_interval_sec * 1000,
        )
        expected = {f.storage_path for f in frames}
        found = {
            obj.name for obj in bucket.list_blobs(prefix=original + "frame-candidates/")
            if obj.size and obj.size > 100
        }
        if not expected.issubset(found):
            raise ValueError(f"평가셋 원본 프레임 {len(expected - found)}개 누락")


class MeasuredVision(GeminiVisionAdapter):
    def __init__(self, record, **kwargs):
        super().__init__(**kwargs)
        self._record = record

    def _parse_response(self, payload, trace_id):
        result = super()._parse_response(payload, trace_id)
        tokens = payload.get("usageMetadata", {})
        self._record(
            "vision", CURRENT.get().message.chunk_work_id,
            prompt_tokens=tokens.get("promptTokenCount", 0),
            total_tokens=tokens.get("totalTokenCount", 0),
            caption=bool(result.visual_caption.strip()), tags=bool(result.scene_tags.strip()),
        )
        return result


class LiveReplay(Replay):
    def __init__(self, folder, scenario):
        super().__init__(folder, scenario)
        self.prefix = prefix(folder)
        bucket = open_bucket(folder)
        self.gcs = GCSStorageClient(bucket_factory=lambda: bucket, bucket_name=bucket.name)

    def _remote(self, storage_path):
        path = Path(storage_path)
        if path.is_absolute() or ".." in path.parts or path.parts[1] not in self.mapping:
            raise ValueError("실험 영상에 속하지 않는 경로입니다.")
        if path.parent.name == "frame-candidates":
            source_id = self.mapping[path.parts[1]]
            original = source_prefix(source_id, self.sources[source_id])
            return original + "frame-candidates/" + path.name
        if path.parent.name not in {"transcription-parts", "keyframes"}:
            raise ValueError("실험 결과 경로가 아닙니다.")
        return self.prefix + storage_path

    async def download_object(self, storage_path, destination):
        self.record("get", storage_path)
        await self.gcs.download_object(self._remote(storage_path), checked(destination))
        if destination.suffix == ".jpg" and not destination.read_bytes().startswith(b"\xff\xd8\xff"):
            raise ValueError("실제 JPEG 프레임이 아닙니다.")

    async def object_exists(self, storage_path):
        self.record("exists", storage_path)
        return await self.gcs.object_exists(self._remote(storage_path))

    async def upload_object_if_absent(self, source, storage_path):
        remote = self._remote(storage_path)
        if not remote.startswith(self.prefix):
            raise ValueError("원본에는 쓸 수 없습니다.")
        self.record("create", storage_path)
        return await self.gcs.upload_object_if_absent(checked(source), remote)

    def make_vision(self, **kwargs):
        endpoint = _build_endpoint(
            project_id=kwargs["project_id"], location=kwargs["location"], model=kwargs["model"],
        )
        transport = LimitedGeminiTransport(endpoint, self.record)
        client = httpx.AsyncClient(
            transport=transport, timeout=kwargs["timeout_sec"], trust_env=False,
        )
        return MeasuredVision(self.record, client=client, **kwargs)

    def install(self):
        # 전사 SDK와 실제 미디어 다운로드는 항상 재생기로 대체한다.
        super().install()
        bootstrap.GeminiVisionAdapter = self.make_vision
        bootstrap.EmbeddingClient = self.make_embedding

    def make_embedding(self, **kwargs):
        async def record_request(request):
            self.record("embedding_http", CURRENT.get().message.batch_id)

        async def record_response(response):
            await response.aread()
            vectors = response.json().get("embeddings", []) if response.is_success else []
            self.record(
                "embed", CURRENT.get().message.batch_id, status=response.status_code,
                size=len(vectors), dimensions=sorted({len(vector) for vector in vectors}),
            )

        client = httpx.AsyncClient(
            trust_env=False, event_hooks={"request": [record_request], "response": [record_response]},
        )
        return EmbeddingClient(client=client, **kwargs)


async def worker(folder, scenario):
    replay = LiveReplay(folder, scenario)
    replay.install()
    replay.record("worker", os.getpid())
    config = settings().model_dump(by_alias=True)
    config.update(
        GCP_PROJECT_ID=os.environ["GCP_PROJECT_ID"],
        GCS_VIDEO_BUCKET_NAME=os.environ["GCS_VIDEO_BUCKET_NAME"],
        VISION_MODEL=MODEL, VISION_LOCATION="global", VISION_TIMEOUT_SEC=25,
        ENRICHMENT_QUEUE_VISIBILITY_TIMEOUT_SEC=120,
        EMBEDDING_QUEUE_VISIBILITY_TIMEOUT_SEC=90, EMBEDDING_TIMEOUT_SEC=30,
        EMBEDDING_API_URL=EMBEDDING_URL,
        EMBEDDING_MODEL_VERSION=os.environ["LIVE_EMBEDDING_MODEL"],
        MAX_RETRIES=1, ENRICHMENT_CONCURRENCY=2,
    )
    await bootstrap.create_production_bootstrap(Settings(_env_file=None, **config))


async def check_duplicate(bucket, folder):
    # 같은 이름을 조건부로 두 번 만들고 첫 내용이 유지되는지 검사한다.
    client = GCSStorageClient(bucket_factory=lambda: bucket, bucket_name=bucket.name)
    path = prefix(folder) + "conditional-check.txt"
    source = checked(folder / "conditional-check.txt")
    source.write_bytes(b"original")
    if not await client.upload_object_if_absent(source, path):
        raise RuntimeError("첫 조건부 생성이 거부됐습니다.")
    source.write_bytes(b"replacement")
    if await client.upload_object_if_absent(source, path):
        raise RuntimeError("중복 생성을 차단하지 못했습니다.")
    await client.download_object(path, source)
    if source.read_bytes() != b"original":
        raise RuntimeError("첫 객체 내용이 바뀌었습니다.")


async def collect(db, folder, scenario, seconds):
    videos = await run.snapshot(db)
    checked(folder / "final.json").write_text(json.dumps(videos, default=str, indent=2))
    stats = await db.fetchrow("""
        SELECT count(*) AS chunks,
            count(*) FILTER (WHERE length(trim(visual_caption)) > 0) AS captions,
            count(*) FILTER (WHERE length(trim(scene_tags)) > 0) AS tags,
            count(*) FILTER (WHERE length(trim(ocr_text)) > 0) AS ocr
        FROM chunk
    """)
    return dict(
        scenario=scenario, seconds=round(seconds, 3), vision=dict(stats),
        statuses=dict(Counter(v["status"] for v in videos)),
        embedding=os.environ["LIVE_EMBEDDING_MODEL"],
        deadlocks=run.count_deadlocks(folder), **await run.audit(db), **run.calls(folder),
    )


async def exercise(folder, sources, scenario):
    mapping = {str(uuid4()): source for source in sources}
    checked(folder / "videos.json").write_text(json.dumps(mapping))
    user = uuid4()
    db = await asyncpg.connect(DATABASE, command_timeout=15)
    try:
        await run.prepare(db)
        await run.seed_videos(db, mapping, user)
        try:
            finished, seconds = await run.run_worker(
                db, folder, scenario, None, 300, module="tools.contention.live",
            )
            summary = await collect(db, folder, scenario, seconds)
            summary["finished"] = finished
            return summary
        finally:
            await run.cleanup(db, user, [UUID(k) for k in mapping])
    finally:
        await db.close()


def cleanup_objects(bucket, folder):
    remote = prefix(folder)
    objects = list(bucket.list_blobs(prefix=remote))
    for obj in objects:
        if not obj.name.startswith(remote):
            raise ValueError("실험 경로 밖입니다.")
        obj.delete(if_generation_match=obj.generation)
    if list(bucket.list_blobs(prefix=remote, max_results=1)):
        raise RuntimeError("실험 객체가 남아 있습니다.")
    return len(objects)


async def check(scenario):
    sources = dict(list(load_sources().items())[:2])
    folder = checked(LIVE / str(uuid4()))
    folder.mkdir(parents=True)
    print(folder.name, flush=True)
    bucket = open_bucket(folder)
    summary = {"scenario": scenario}
    try:
        if list(bucket.list_blobs(prefix=prefix(folder), max_results=1)):
            raise ValueError("사용 중인 경로입니다.")
        check_frames(bucket, sources)
        try:
            await check_duplicate(bucket, folder)
            summary["conditional_write"] = True
            summary.update(await exercise(folder, sources, scenario))
        finally:
            summary["cleaned"] = cleanup_objects(bucket, folder)
    finally:
        bucket.client.close()
        checked(folder / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))
    if (
        not summary["finished"] or summary["statuses"] != {"READY": 2}
        or summary["running"] or any(summary["duplicates"].values()) or summary["deadlocks"]
        or summary["vision"]["chunks"] != 19 or summary["vision"]["captions"] != 19
        or summary["vision"]["tags"] != 19 or summary["rows"]["vector_index_entry"] != 19
    ):
        raise RuntimeError("실제 응답 또는 저장 결과를 확인하세요.")


def main():
    validate_environment()
    logger.remove()
    logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)
    if len(sys.argv) == 3:
        asyncio.run(worker(checked(Path(sys.argv[1])), sys.argv[2]))
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=("normal", "last"))
    options = parser.parse_args()
    asyncio.run(check(options.scenario))


if __name__ == "__main__":
    main()
