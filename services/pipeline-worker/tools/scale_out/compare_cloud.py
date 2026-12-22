"""Bounded, opt-in external calls for the paired four-video calibration only."""
import argparse
import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from uuid import UUID, uuid4

import google.auth
import httpx
from google.cloud import speech_v2, storage

from src.infra.ai import stt_batch_callable
from src.infra.ai.embedding_client import EmbeddingClient
from src.infra.ai.gemini_vision_adapter import GeminiVisionAdapter, _build_endpoint
from src.infra.ai.google_stt_adapter import GoogleSTTAdapter
from tools.contention import limited_vision
from .safety import OUT, check_memory
from .worker import OfflineReplay, checked, replay

BASE = OUT / "comparison"
LOCAL = BASE / "runtime"
MODEL = "gemini-3.5-flash-lite"
GPU_URL = "http://127.0.0.1:57821"
AUDIO_SHA = "85448f400d9ee9f382b787aca609cd51257a458a7fee7e6c4332ea0fd95cc2e9"
FRAME_SHA = "ea0e04be04c8b4cfa54e7af4905d2566d7a7e96dfda9228fe5b89ffc19d33153"
COST = {"stt": .016, "vision": .043008, "gcs": .0001}


def append(path, **fields):
    with checked(path).open("a") as stream:
        print(json.dumps(dict(t=time.time(), **fields), default=str, ensure_ascii=False), file=stream)
        stream.flush()
        os.fsync(stream.fileno())


def reserve(kind, action, number=None):
    check_memory()
    if number is None:
        number = limited_vision.reserve_attempt(checked(BASE / (kind + ".ledger")))
    extra = 5 * COST["gcs"] + .5 / 1024 if kind == "stt" else 0
    if kind == "gcs" and action == "POST":
        extra = .1 / 1024
    append(BASE / "budget.jsonl", kind=kind, number=number, usd=COST[kind]+extra, action=action)
    return number


def credentials():
    if any(os.getenv(k) for k in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG",
                                  "STORAGE_EMULATOR_HOST", "GOOGLE_CLOUD_UNIVERSE_DOMAIN")):
        raise ValueError("Expected the original ADC environment")
    creds, project = google.auth.default()
    if not project or project != creds.quota_project_id or not (BASE / "gpu-inference.jsonl").is_file():
        raise RuntimeError("Missing calibration prerequisites")
    return project


def media(name, digest):
    payload = checked(LOCAL / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise RuntimeError("Synthetic fixture changed")
    return payload


def seed_name():
    return "pipeline-comparison/" + str(UUID((LOCAL / "seed").read_text())) + "/audio.flac"


def gcs(action):
    client = storage.Client(project=credentials())
    send = client._http.send

    def guard(request, **kwargs):
        reserve("gcs", request.method)
        return send(request, **kwargs)

    client._http.send = guard
    marker = LOCAL / "seed"
    if action == "upload":
        with marker.open("x") as f:
            f.write(str(uuid4()))
    bucket = client.bucket((LOCAL / "bucket").read_text().strip())
    obj = bucket.blob(seed_name())
    if action == "upload":
        obj.upload_from_string(media("audio.flac", AUDIO_SHA), content_type="audio/flac",
                               if_generation_match=0, timeout=20, retry=None)
        (LOCAL / "generation").write_text(str(obj.generation))
        print("created", obj.size, flush=True)
    else:
        obj.delete(if_generation_match=int((LOCAL / "generation").read_text()), timeout=20, retry=None)
        remaining = list(bucket.list_blobs(prefix=seed_name(), versions=True, retry=None, timeout=20))
        if remaining:
            raise RuntimeError("Seed still exists")
        print("verified remaining 0", flush=True)
        (LOCAL / "generation").unlink()
        marker.unlink()


def speech_client(project, uri, log):
    submit = speech_v2.SpeechAsyncClient.batch_recognize
    parse = stt_batch_callable._parse_batch_recognize_response

    async def bounded_submit(client, *, request, timeout, retry):
        if len(request.files) != 1 or request.files[0].uri != uri or request.config.model != "chirp_3":
            raise ValueError("Unexpected STT request")
        num = reserve("stt", log.parent.name)
        append(log, event="stt_submit", number=num)
        if retry is not None:
            raise ValueError("STT submit must disable retries")
        return await submit(client, request=request, timeout=timeout, retry=None)

    def billed(response, *args, **kwargs):
        usage = getattr(response, "total_billed_duration", None)
        append(log, event="stt_billed", seconds=usage.total_seconds() if usage else None)
        return parse(response, *args, **kwargs)

    speech_v2.SpeechAsyncClient.batch_recognize = bounded_submit
    stt_batch_callable._parse_batch_recognize_response = billed
    call = stt_batch_callable.build_stt_callable(project_id=project, location="us", recognizer="",
                                                  model="chirp_3", submit_timeout_sec=15, operation_timeout_sec=90)
    return GoogleSTTAdapter(call, max_retries=0)


def vision_client(project, log):
    limited_vision.LEDGER = BASE / "vision.ledger"
    limited_vision.checked = checked
    params = dict(project_id=project, location="global", model=MODEL)

    def event(name, number, **fields):
        if name == "gemini_send":
            reserve("vision", log.parent.name, number)
        append(log, event=name, number=number, **fields)

    async def usage(response):
        await response.aread()
        if response.is_success:
            append(log, event="tokens", usage=response.json().get("usageMetadata", {}))

    transport = limited_vision.LimitedGeminiTransport(_build_endpoint(**params), event)
    client = httpx.AsyncClient(transport=transport, trust_env=False, timeout=30, event_hooks={"response": [usage]})
    return GeminiVisionAdapter(**params, timeout_sec=30, max_output_tokens=2048, client=client)


class ActualCalls(OfflineReplay):
    def __init__(self, folder):
        super().__init__(folder, "short")
        config = json.loads((folder / "config.json").read_text())["args"]
        if config["mode"] != "real" or config["count"] != 4 or config["rate"] or config["fault"]:
            raise RuntimeError("Unexpected billable scenario")
        project = credentials()
        self.log = folder / "provider.jsonl"
        self.uri = "gs://" + (LOCAL / "bucket").read_text().strip() + "/" + seed_name()
        self.frame = media("frame.jpg", FRAME_SHA)
        self.stt = speech_client(project, self.uri, self.log)
        self.vision = vision_client(project, self.log)
        self.embedding = EmbeddingClient(base_url=GPU_URL, timeout_sec=15, max_retries=0, model_version="bge-m3",
                                         client=httpx.AsyncClient(trust_env=False))

    def probe_duration_ms(self, input_file):
        return 13779

    def extract_frame_candidate(self, input_file, output_file, **kwargs):
        checked(output_file).write_bytes(self.frame)

    @contextmanager
    def measure(self, stage, key):
        self.record("call", key, stage=stage)
        started = time.monotonic()
        status = "ok"
        try:
            yield
        except Exception as exc:
            status = getattr(exc, "code", type(exc).__name__)
            append(self.log, event="error", stage=stage, code=status)
            raise
        finally:
            self.record("return", key, stage=stage, seconds=time.monotonic()-started, status=status)

    async def transcribe(self, *, audio_uri, **kwargs):
        message = replay.CURRENT.get().message
        with self.measure("stt", f"{message.video_id}/{message.part_index}"):
            result = await self.stt.transcribe(audio_uri=self.uri, **kwargs)
        append(self.log, event="transcript", result=asdict(result))
        return result

    async def extract_caption(self, keyframe_path, *, trace_id):
        if checked(Path(keyframe_path)).read_bytes() != self.frame:
            raise ValueError("Only the synthetic image is eligible")
        with self.measure("vision", replay.CURRENT.get().message.chunk_work_id):
            return await self.vision.extract_caption(keyframe_path, trace_id=trace_id)

    async def extract_ocr(self, keyframe_path, *, trace_id):
        return await self.vision.extract_ocr(keyframe_path, trace_id=trace_id)

    async def extract_scene_tags(self, keyframe_path, *, trace_id):
        return await self.vision.extract_scene_tags(keyframe_path, trace_id=trace_id)

    async def embed_texts(self, texts, *, trace_id, model_version):
        with self.measure("embed", replay.CURRENT.get().message.batch_id):
            result = await self.embedding.embed_texts(texts, trace_id=trace_id, model_version=model_version)
        append(self.log, event="embed_response", trace=trace_id, dim=len(result.embeddings[0]))
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("upload", "delete"))
    gcs(parser.parse_args().action)
