"""Inject timed external adapters into the production consumer of the selected revision."""
import asyncio
import fcntl
import json
import os
import sys
import tempfile
from pathlib import Path

from loguru import logger

from .safety import OUT, URL, check_memory, offline
from .worker import OfflineReplay, Settings, checked, replay

LIMITS = dict(PREPROCESS_REQUEST=4, NORMALIZE_VIDEO=2, TRANSCRIBE_PART=4,
              ASSEMBLE_CHUNKS=4, ENRICH_CHUNK=2, EMBED_BATCH=1)


def comparison_settings(legacy, mode):
    config = replay.settings().model_dump(by_alias=True)
    config.update(
        DATABASE_URL=URL + ("_before" if legacy else ""), PREPROCESS_CONCURRENCY=4,
        NORMALIZATION_CONCURRENCY=2, STT_PART_CONCURRENCY=4, ASSEMBLY_CONCURRENCY=4,
        ENRICHMENT_CONCURRENCY=2, EMBEDDING_CONCURRENCY=1, WORKER_LOCAL_CONCURRENCY=4,
        EMBEDDING_BATCH_SIZE=1, POLL_INTERVAL_SEC=0.1, MAX_RETRIES=0,
        EMBEDDING_MODEL_VERSION="bge-m3", STAGE_MAX_DELIVERY_ATTEMPTS=3,
    )
    if mode in ("real", "replay"):
        config.update(MAX_AUDIO_DURATION_SEC=60, NORMALIZATION_QUEUE_VISIBILITY_TIMEOUT_SEC=90,
                      STT_SUBMIT_TIMEOUT_SEC=15, STT_OPERATION_TIMEOUT_SEC=90,
                      TRANSCRIPTION_QUEUE_VISIBILITY_TIMEOUT_SEC=120, VISION_TIMEOUT_SEC=30,
                      ENRICHMENT_QUEUE_VISIBILITY_TIMEOUT_SEC=45, EMBEDDING_TIMEOUT_SEC=15,
                      EMBEDDING_QUEUE_VISIBILITY_TIMEOUT_SEC=30, STAGE_MAX_DELIVERY_ATTEMPTS=1)
    return Settings(_env_file=None, **config)


def next_delay(folder, stage, delays):
    with (folder / (stage + ".index")).open("a+") as counter:
        fcntl.flock(counter, fcntl.LOCK_EX)
        index = os.fstat(counter.fileno()).st_size
        counter.write(".")
        counter.flush()
    return delays[index % len(delays)]


class TimedReplay(OfflineReplay):
    def __init__(self, folder):
        super().__init__(folder, "short")
        self.samples = json.loads((folder / "delays.json").read_text())
        if any(not self.samples[stage] for stage in ("stt", "vision", "embed")):
            raise ValueError("Missing delay samples")

    async def delay(self, stage, key, seconds):
        wait = next_delay(self.folder, stage, self.samples[stage])
        self.record("call", key, stage=stage, seconds=wait)
        try:
            await self._pause_victim(stage)
            await asyncio.sleep(wait)
        finally:
            self.record("return", key, stage=stage)


async def main():
    folder = checked(Path(sys.argv[1]))
    mode, legacy = sys.argv[2], sys.argv[3] == "before"
    if folder.parent != OUT / "comparison" or mode not in ("short", "replay", "real"):
        raise ValueError("Invalid local scenario")
    original = replay.checked
    replay.checked = lambda path: original(path) if path.is_relative_to(replay.ART) else checked(path)
    logger.remove()
    logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)
    if mode == "real":
        check_memory()
        from .compare_cloud import ActualCalls

        adapter = ActualCalls(folder)
    else:
        offline()
        adapter = TimedReplay(folder)
    settings = comparison_settings(legacy, mode)
    adapter.install()
    with tempfile.TemporaryDirectory(dir=folder / "workdirs") as tmp:
        tempfile.tempdir = tmp
        adapter.record("worker", os.getpid(), source=str(Path(replay.bootstrap.__file__).resolve()))
        await replay.bootstrap.create_production_bootstrap(settings)


if __name__ == "__main__":
    asyncio.run(main())

