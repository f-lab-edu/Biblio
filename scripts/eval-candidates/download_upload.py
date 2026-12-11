"""후보 목록의 영상을 우선순위대로 720p mp4로 받아 GCS에 올리고 로컬 파일을 지운다.

사용법:
    python download_upload.py --list artifacts/eval-candidates/2026-12/download_queue.json
    python download_upload.py --list queue.json --max-videos 1      # 시험 실행

입력 목록: [{"video_id": "...", "priority": 1, ...}, ...] (priority 오름차순으로 처리)
상태 파일(download_state.json)에 편마다 결과를 남겨, 다시 실행하면 끝난 편은 건너뛴다.
포맷 선택은 ~/project/youtube/download.py 와 같은 방식(영상+음성을 받아 mp4로 병합)이다.

동작 규칙
- 동시 3편, 각 다운로드 시작 사이 5~15초. 차단 신호(봇 확인, 429)가 한 번이라도 나오면 동시 1편, 편 사이 30~90초로 낮춘다.
- 차단 신호: 5/15/45분 대기 후 재시도. 차단이 3번 연속이면 전체 중단(종료 코드 3).
- 비공개·삭제·연령/지역 제한: 건너뛰고 사유 기록. 네트워크 오류: 1분 뒤 최대 3회.
- 업로드 실패: 로컬 파일을 남기고, 3번 연속이면 전체 중단(종료 코드 4).
- 최대 편수와 총 업로드 용량을 넘으면 멈춘다.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from yt_dlp import YoutubeDL

from yt_common import (
    GCS_PREFIX,
    MAX_HEIGHT,
    OUTPUT_DIR,
    ErrorKind,
    classify_error,
    eval_artifact_path,
    require_youtube_id,
    ydl_base_options,
)

STATE_FILE = OUTPUT_DIR / "download_state.json"
WORK_DIR = OUTPUT_DIR / ".download_tmp"
LOG_FILE = OUTPUT_DIR / "download.log"

FAST_PARALLEL = 3
FAST_STAGGER_SEC = (5, 15)
SLOW_GAP_SEC = (30, 90)
BOT_BACKOFF_SEC = (300, 900, 2700)
MAX_CONSECUTIVE_BOT = 3
NETWORK_RETRY_WAIT_SEC = 60
MAX_NETWORK_RETRIES = 3
MAX_UPLOAD_FAILURES = 3
DEFAULT_MAX_VIDEOS = 100
DEFAULT_MAX_TOTAL_GB = 50

EXIT_BOT_STOP = 3
EXIT_UPLOAD_STOP = 4


class StopRun(Exception):
    """전체 작업을 멈춰야 하는 상황. exit_code를 함께 담는다."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as output:
        output.write(line + "\n")


class RunState:
    """편별 결과와 전체 카운터를 관리하고 파일에 저장한다. 여러 스레드가 함께 쓴다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.videos: dict[str, dict] = {}
        if STATE_FILE.exists():
            self.videos = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        self.consecutive_bot = 0
        self.upload_failures = 0
        self.slow_mode = False

    def is_finished(self, video_id: str) -> bool:
        return self.videos.get(video_id, {}).get("status") in ("done", "skipped")

    def uploaded_count(self) -> int:
        return sum(1 for entry in self.videos.values() if entry.get("status") == "done")

    def uploaded_bytes(self) -> int:
        return sum(entry.get("bytes", 0) for entry in self.videos.values() if entry.get("status") == "done")

    def record(self, video_id: str, **fields) -> None:
        with self._lock:
            entry = self.videos.setdefault(video_id, {})
            entry.update(fields, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
            STATE_FILE.write_text(json.dumps(self.videos, ensure_ascii=False, indent=1), encoding="utf-8")

    def note_bot(self) -> int:
        with self._lock:
            self.consecutive_bot += 1
            if not self.slow_mode:
                self.slow_mode = True
                log("차단 신호를 받아 느린 모드로 전환: 동시 1편, 편 사이 30~90초")
            return self.consecutive_bot

    def note_success(self) -> None:
        with self._lock:
            self.consecutive_bot = 0
            self.upload_failures = 0


def download_options(video_dir: Path) -> dict:
    """~/project/youtube/download.py 와 같은 포맷 선택으로 720p 이하 mp4를 받는다."""
    return {
        **ydl_base_options(),
        "format": (
            f"bestvideo[height<={MAX_HEIGHT}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={MAX_HEIGHT}]+bestaudio/"
            f"best[height<={MAX_HEIGHT}]"
        ),
        "merge_output_format": "mp4",
        "outtmpl": str(video_dir / "%(id)s.%(ext)s"),
        "writeinfojson": True,
    }


def download_video(video_id: str, video_dir: Path) -> Path:
    video_dir.mkdir(parents=True, exist_ok=True)
    with YoutubeDL(download_options(video_dir)) as ydl:
        ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
    video_file = video_dir / f"{video_id}.mp4"
    if not video_file.exists():
        raise RuntimeError(f"다운로드 후 mp4 파일이 없습니다: {video_file}")
    return video_file


def upload_to_gcs(video_dir: Path) -> None:
    """영상과 info.json을 GCS에 올린다. 실패하면 CalledProcessError를 낸다."""
    files = [str(path) for path in sorted(video_dir.iterdir()) if path.suffix in (".mp4", ".json")]
    subprocess.run(["gcloud", "storage", "cp", *files, f"{GCS_PREFIX}/"], check=True, capture_output=True, text=True)


def wait_after_bot_signal(video_id: str, state: RunState, error: Exception) -> None:
    """차단 신호가 연속 상한에 닿으면 실행을 멈추고, 아니면 정해진 시간만큼 기다린다."""
    count = state.note_bot()
    if count >= MAX_CONSECUTIVE_BOT:
        raise StopRun(f"차단 신호 {count}번 연속: {video_id}", EXIT_BOT_STOP) from error
    wait = BOT_BACKOFF_SEC[count - 1]
    log(f"[{video_id}] 차단 신호({count}번 연속). {wait // 60}분 대기 후 재시도")
    time.sleep(wait)


def download_with_retries(video_id: str, video_dir: Path, state: RunState) -> Path | None:
    """오류 종류에 따라 재시도·건너뛰기·중단을 정한다. 건너뛰면 None을 돌려준다."""
    network_retries = 0
    while True:
        try:
            return download_video(video_id, video_dir)
        except Exception as error:  # noqa: BLE001 - 종류별로 나눠 처리한다
            message = str(error)
            kind = classify_error(message)
            if kind == ErrorKind.BOT:
                wait_after_bot_signal(video_id, state, error)
                continue
            if kind == ErrorKind.NETWORK and network_retries < MAX_NETWORK_RETRIES:
                network_retries += 1
                log(f"[{video_id}] 네트워크 오류. 1분 뒤 재시도 {network_retries}/{MAX_NETWORK_RETRIES}")
                time.sleep(NETWORK_RETRY_WAIT_SEC)
                continue
            status = "skipped" if kind == ErrorKind.PERMANENT else "failed"
            state.record(video_id, status=status, reason=f"{kind}: {message[:300]}")
            log(f"[{video_id}] {status}: {message[:200]}")
            return None


def process_video(video_id: str, state: RunState) -> None:
    """한 편을 받아 올리고 로컬 파일을 지운다."""
    video_dir = WORK_DIR / video_id
    video_file = download_with_retries(video_id, video_dir, state)
    if video_file is None:
        return
    size = video_file.stat().st_size
    try:
        upload_to_gcs(video_dir)
    except subprocess.CalledProcessError as error:
        state.upload_failures += 1
        state.record(video_id, status="failed", reason=f"upload: {error.stderr[-300:]}", local_path=str(video_dir))
        log(f"[{video_id}] 업로드 실패({state.upload_failures}번 연속). 로컬 파일 보존: {video_dir}")
        if state.upload_failures >= MAX_UPLOAD_FAILURES:
            raise StopRun("업로드 실패 3번 연속", EXIT_UPLOAD_STOP) from error
        return
    shutil.rmtree(video_dir, ignore_errors=True)
    state.note_success()
    state.record(video_id, status="done", bytes=size, gcs_uri=f"{GCS_PREFIX}/{video_id}.mp4")
    log(f"[{video_id}] 완료 {size / 1e6:.0f}MB (누적 {state.uploaded_count()}편, {state.uploaded_bytes() / 1e9:.1f}GB)")


def within_limits(state: RunState, max_videos: int, max_bytes: int) -> bool:
    return state.uploaded_count() < max_videos and state.uploaded_bytes() < max_bytes


def run_fast_batch(batch: list[str], state: RunState) -> None:
    """동시 3편. 각 다운로드 시작 사이에 5~15초를 둔다."""
    with ThreadPoolExecutor(max_workers=FAST_PARALLEL) as pool:
        futures = []
        for index, video_id in enumerate(batch):
            if index:
                time.sleep(random.uniform(*FAST_STAGGER_SEC))
            futures.append(pool.submit(process_video, video_id, state))
        for future in futures:
            future.result()


def run_queue(pending: list[str], state: RunState, max_videos: int, max_bytes: int) -> None:
    while pending and within_limits(state, max_videos, max_bytes):
        if state.slow_mode:
            process_video(pending.pop(0), state)
            time.sleep(random.uniform(*SLOW_GAP_SEC))
            continue
        room = max_videos - state.uploaded_count()
        batch, pending = pending[: min(FAST_PARALLEL, room)], pending[min(FAST_PARALLEL, room):]
        run_fast_batch(batch, state)


def load_queue(list_file: Path) -> list[str]:
    items = json.loads(list_file.read_text(encoding="utf-8"))
    items.sort(key=lambda item: item.get("priority", 99))
    return [require_youtube_id(item["video_id"]) for item in items]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="후보 영상을 받아 GCS에 올린다.")
    parser.add_argument("--list", type=eval_artifact_path, required=True, help="다운로드 목록 JSON (artifacts/eval-candidates 아래)")
    parser.add_argument("--max-videos", type=int, default=DEFAULT_MAX_VIDEOS)
    parser.add_argument("--max-total-gb", type=float, default=DEFAULT_MAX_TOTAL_GB)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    state = RunState()
    pending = [video_id for video_id in load_queue(args.list) if not state.is_finished(video_id)]
    log(f"시작: 남은 {len(pending)}편, 이미 완료 {state.uploaded_count()}편, 상한 {args.max_videos}편/{args.max_total_gb}GB")
    try:
        run_queue(pending, state, args.max_videos, int(args.max_total_gb * 1e9))
    except StopRun as stop:
        log(f"중단: {stop}. 재개하려면 같은 명령을 다시 실행")
        return stop.exit_code
    log(f"종료: 완료 {state.uploaded_count()}편, {state.uploaded_bytes() / 1e9:.1f}GB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
