"""평가셋 후보 수집 스크립트가 함께 쓰는 설정, 요청 간격 제어, 오류 분류."""

from __future__ import annotations

import fcntl
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_ARTIFACT_ROOT = (REPO_ROOT / "artifacts" / "eval-candidates").resolve()
OUTPUT_DIR = EVAL_ARTIFACT_ROOT / "2026-12"
EXCLUDE_IDS_FILE = OUTPUT_DIR / "exclude_video_ids.txt"
THROTTLE_STATE_FILE = OUTPUT_DIR / ".throttle_state.json"
THROTTLE_LOCK_FILE = OUTPUT_DIR / ".throttle.lock"

GCS_PREFIX = "gs://biblio-perf-ed2d3cb0-video/eval-candidates"
MAX_HEIGHT = 720

# YouTube 영상 ID: 영문·숫자·_·- 11자
YOUTUBE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")

# 후보 조건 (계획서 D10, 8.1)
MIN_UPLOAD_DATE = "20250101"
MIN_DURATION_SEC = 300
MAX_DURATION_SEC = 3600

# 검색 요청 간격: 5초에서 시작, 차단 신호마다 2배, 최대 60초
BASE_INTERVAL_SEC = 5.0
MAX_INTERVAL_SEC = 60.0

BOT_MARKERS = ("sign in to confirm", "not a bot", "http error 429", "too many requests")
PERMANENT_MARKERS = (
    "private video",
    "video unavailable",
    "has been removed",
    "age-restricted",
    "confirm your age",
    "not available in your country",
    "members-only",
    "premieres in",
    "this live event",
)
NETWORK_MARKERS = ("timed out", "connection reset", "temporary failure", "network is unreachable", "read operation timed out")


def eval_artifact_path(raw_path: str) -> Path:
    """명령줄로 받은 경로를 정규화하고, artifacts/eval-candidates 밖이면 중단한다."""
    resolved = Path(raw_path).resolve()
    if not resolved.is_relative_to(EVAL_ARTIFACT_ROOT):
        raise SystemExit(f"경로는 {EVAL_ARTIFACT_ROOT} 아래여야 한다: {resolved}")
    return resolved


def require_youtube_id(value: str) -> str:
    """파일에서 읽은 영상 ID가 YouTube ID 형식인지 확인한다. 명령 인자에 넣기 전에 쓴다."""
    if not YOUTUBE_ID_PATTERN.fullmatch(value):
        raise ValueError(f"YouTube 영상 ID 형식이 아니다: {value!r}")
    return value


@dataclass(frozen=True)
class ErrorKind:
    BOT = "bot"
    PERMANENT = "permanent"
    NETWORK = "network"
    UNKNOWN = "unknown"


def classify_error(message: str) -> str:
    """yt-dlp 오류 메시지를 처리 방식이 다른 네 종류로 나눈다."""
    lowered = message.lower()
    if any(marker in lowered for marker in BOT_MARKERS):
        return ErrorKind.BOT
    if any(marker in lowered for marker in PERMANENT_MARKERS):
        return ErrorKind.PERMANENT
    if any(marker in lowered for marker in NETWORK_MARKERS):
        return ErrorKind.NETWORK
    return ErrorKind.UNKNOWN


def load_excluded_ids() -> set[str]:
    """규모 데이터(maywell)에 들어 있는 videoId 목록을 읽는다."""
    if not EXCLUDE_IDS_FILE.exists():
        raise FileNotFoundError(f"제외 목록이 없습니다: {EXCLUDE_IDS_FILE}")
    return {line.strip() for line in EXCLUDE_IDS_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}


def ydl_base_options() -> dict:
    """모든 yt-dlp 호출에 공통으로 쓰는 옵션."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "js_runtimes": {"node": {}},
    }


def _read_throttle_state() -> dict:
    if not THROTTLE_STATE_FILE.exists():
        return {"last_request": 0.0, "interval": BASE_INTERVAL_SEC}
    return json.loads(THROTTLE_STATE_FILE.read_text(encoding="utf-8"))


def _write_throttle_state(state: dict) -> None:
    THROTTLE_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def wait_for_request_slot() -> None:
    """여러 워커가 함께 쓰는 파일 락으로 검색 요청을 한 번에 하나씩, 정해진 간격으로 보낸다."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with THROTTLE_LOCK_FILE.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = _read_throttle_state()
            jitter = random.uniform(0, 1.0)
            remaining = state["last_request"] + state["interval"] + jitter - time.time()
            if remaining > 0:
                time.sleep(remaining)
            state["last_request"] = time.time()
            _write_throttle_state(state)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def report_bot_signal() -> float:
    """차단 신호를 받으면 공용 요청 간격을 2배로 늘리고 새 간격을 돌려준다."""
    with THROTTLE_LOCK_FILE.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = _read_throttle_state()
            state["interval"] = min(state["interval"] * 2, MAX_INTERVAL_SEC)
            _write_throttle_state(state)
            return state["interval"]
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
