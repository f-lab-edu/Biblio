"""Run the same local HTTP registration workload in either core-api source tree."""
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from uuid import UUID, uuid4

import jwt
from ingress import ExternalUrlVideoCreateRequest, http_sender, timed_burst
from safety import OUT, ROOT, URL, offline
from tests.support import TEST_JWT_SIGNING_KEY


async def instruction():
    return (await asyncio.to_thread(sys.stdin.readline)).strip()


def record_response(output, trace, start, response, monotonic_start=None):
    end = time.time()
    monotonic_end = time.monotonic()
    status = response.status_code if response else 0
    video = response.json()["video_id"] if status == 202 else None
    echo = response is not None and response.headers.get("X-Trace-Id") == str(trace)
    record = dict(trace=str(trace), start=start, due=start, end=end,
                  status=status, video=video, echo=echo)
    if monotonic_start is not None:
        record.update(monotonic_start=monotonic_start, monotonic_end=monotonic_end)
    output.write(json.dumps(record) + "\n")


def k6_environment(user, port):
    token = jwt.encode({"requester_user_id": str(user), "exp": int(time.time()) + 3600},
                       TEST_JWT_SIGNING_KEY, algorithm="HS256")
    return {**os.environ, "LOOPBACK_PORT": str(port), "LOCAL_JWT": "Bearer " + token,
            "TRACE_PREFIX": str(uuid4())[:-12], "K6_NO_USAGE_REPORT": "true",
            "NO_PROXY": "*", "no_proxy": "*"}


async def run_k6(folder, user, port):
    with (folder / "k6.log").open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            "k6", "run", "--quiet", "--address=", "--log-format=raw", "--no-color",
            "--summary-export", folder / "k6.json", "--console-output", folder / "k6-requests.log",
            ROOT / "load-tests/k6/scenarios/pipeline-video.js",
            env=k6_environment(user, port), stdout=log, stderr=log,
        )
        (folder / "generator.pid").write_text(str(process.pid))
        try:
            code = await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    if code not in (0, 99):
        raise RuntimeError(f"k6 exit {code}")
    metrics = json.loads((folder / "k6.json").read_text())["metrics"]
    return dict(code=code, dropped=metrics.get("dropped_iterations", {}).get("count", 0),
                submitted=metrics["submitted"]["count"])


async def run(folder, user, count, legacy):
    stats = dict(mode="http")
    if int(os.environ.get("PER_MINUTE", "0")):
        stats["clock_path"] = str(folder / "ingress-clock.jsonl")
    url = URL + ("_before" if legacy else "")
    payload = ExternalUrlVideoCreateRequest(
        title="scale-out", category="IT", input_type="EXTERNAL_URL", source_url="https://youtu.be/offline",
    )
    with (folder / "http.jsonl").open("x", buffering=1) as log:
        def observe(*args):
            record_response(log, *args)

        async with http_sender("http", payload, user, stats, database_url=url,
                               legacy=legacy, observe=observe) as send:
            print("ready", flush=True)
            if await instruction() != "warm":
                return
            await send(uuid4(), 1)
            print("warm", flush=True)
            command = await instruction()
            if command == "burst":
                report, _ = await timed_burst(count, send, stats)
            elif command == "rate":
                report = await run_k6(folder, user, stats["loopback_port"])
            else:
                return
            print(json.dumps(report), flush=True)
            await instruction()


if __name__ == "__main__":
    offline()
    logging.disable(logging.CRITICAL)
    directory = Path(sys.argv[1]).resolve()
    if directory.parent != OUT / "comparison":
        raise ValueError("Invalid experiment path")
    asyncio.run(run(directory, UUID(sys.argv[2]), int(sys.argv[3]), sys.argv[4] == "before"))
