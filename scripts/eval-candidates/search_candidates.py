"""유튜브 검색으로 평가셋 후보 영상의 정보만 모은다. 영상은 내려받지 않는다.

사용법:
    python search_candidates.py --topic it --query "도커 입문 강의" --query "쿠버네티스 개념"
    python search_candidates.py --topic econ --queries-file econ_queries.txt --per-query 15 --newest-first

결과는 artifacts/eval-candidates/2026-12/raw/<topic>.jsonl 에 한 줄씩 추가된다.
조건(업로드일, 길이, 라이브 여부, 규모 데이터 중복)을 통과했는지와 탈락 사유를 함께 적는다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

from yt_dlp import YoutubeDL

from yt_common import (
    MAX_DURATION_SEC,
    MIN_DURATION_SEC,
    MIN_UPLOAD_DATE,
    OUTPUT_DIR,
    ErrorKind,
    classify_error,
    eval_artifact_path,
    load_excluded_ids,
    report_bot_signal,
    wait_for_request_slot,
    ydl_base_options,
)

RAW_DIR = OUTPUT_DIR / "raw"
TOPIC_PATTERN = re.compile(r"[a-z0-9_-]+")
DESCRIPTION_LIMIT = 600
MAX_BOT_RETRIES = 3
SEARCH_RESULTS_URL = "https://www.youtube.com/results"
# 유튜브 검색 필터 값: 올해 업로드된 동영상만 (날짜순 정렬 값은 유튜브가 무시해 쓰지 않는다)
THIS_YEAR_VIDEOS_ONLY = "EgQIBRAB"


def run_with_throttle(url: str, options: dict) -> dict | None:
    """요청 간격을 지켜 yt-dlp 정보 조회를 한다. 차단 신호면 간격을 늘려 재시도한다."""
    for _attempt in range(MAX_BOT_RETRIES):
        wait_for_request_slot()
        try:
            with YoutubeDL(options) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as error:  # noqa: BLE001 - 종류별로 나눠 처리한다
            kind = classify_error(str(error))
            if kind != ErrorKind.BOT:
                print(f"  조회 실패({kind}): {url} :: {error}", file=sys.stderr)
                return None
            interval = report_bot_signal()
            print(f"  차단 신호. 요청 간격을 {interval:.0f}초로 늘림", file=sys.stderr)
            time.sleep(interval)
    raise RuntimeError(f"차단 신호가 {MAX_BOT_RETRIES}번 연속 나와 중단: {url}")


def search_video_ids(query: str, per_query: int, newest_first: bool) -> list[dict]:
    """검색 결과 목록(제목·길이 등 요약 정보)만 가져온다. newest_first면 올해 업로드된 동영상만 검색한다."""
    options = {**ydl_base_options(), "extract_flat": "in_playlist", "playlistend": per_query}
    if newest_first:
        search_url = f"{SEARCH_RESULTS_URL}?search_query={quote_plus(query)}&sp={THIS_YEAR_VIDEOS_ONLY}"
    else:
        search_url = f"ytsearch{per_query}:{query}"
    result = run_with_throttle(search_url, options)
    return list(result.get("entries") or []) if result else []


def reject_reason_from_summary(entry: dict, excluded_ids: set[str], seen_ids: set[str]) -> str | None:
    """상세 조회 전에 요약 정보만으로 거를 수 있는 사유를 찾는다."""
    video_id = entry.get("id")
    duration = entry.get("duration") or 0
    if not video_id:
        return "id 없음"
    if video_id in seen_ids:
        return "이미 수집함"
    if video_id in excluded_ids:
        return "규모 데이터와 중복"
    if duration and not MIN_DURATION_SEC <= duration <= MAX_DURATION_SEC:
        return f"길이 {duration}초"
    return None


def reject_reason_from_detail(info: dict) -> str | None:
    """상세 정보로 업로드일, 길이, 라이브 여부를 확인한다."""
    upload_date = info.get("upload_date") or ""
    duration = info.get("duration") or 0
    if upload_date < MIN_UPLOAD_DATE:
        return f"업로드일 {upload_date or '알 수 없음'}"
    if not MIN_DURATION_SEC <= duration <= MAX_DURATION_SEC:
        return f"길이 {duration}초"
    if info.get("was_live") or info.get("live_status") in ("is_live", "was_live", "is_upcoming"):
        return "라이브 영상"
    return None


def build_record(info: dict, topic: str, query: str, reject_reason: str | None) -> dict:
    """후보 판정에 필요한 정보만 골라 한 줄 기록을 만든다."""
    subtitles = info.get("subtitles") or {}
    automatic = info.get("automatic_captions") or {}
    return {
        "video_id": info.get("id"),
        "url": info.get("webpage_url") or f"https://www.youtube.com/watch?v={info.get('id')}",
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "channel_id": info.get("channel_id"),
        "duration_sec": info.get("duration"),
        "upload_date": info.get("upload_date"),
        "language": info.get("language"),
        "view_count": info.get("view_count"),
        "categories": info.get("categories"),
        "chapters": [chapter.get("title") for chapter in (info.get("chapters") or [])],
        "has_manual_subtitles": sorted(subtitles.keys())[:10],
        "has_auto_ko_or_en": [lang for lang in ("ko", "en") if lang in automatic],
        "description": (info.get("description") or "")[:DESCRIPTION_LIMIT],
        "topic": topic,
        "query": query,
        "passes_filter": reject_reason is None,
        "reject_reason": reject_reason,
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def load_seen_ids(raw_file: Path) -> set[str]:
    if not raw_file.exists():
        return set()
    return {json.loads(line)["video_id"] for line in raw_file.read_text(encoding="utf-8").splitlines() if line.strip()}


def collect_for_query(
    query: str, topic: str, per_query: int, newest_first: bool, raw_file: Path, excluded_ids: set[str]
) -> tuple[int, int]:
    """검색어 하나를 처리하고 (통과 수, 조회 수)를 돌려준다."""
    seen_ids = load_seen_ids(raw_file)
    passed = 0
    checked = 0
    for entry in search_video_ids(query, per_query, newest_first):
        if reject_reason_from_summary(entry, excluded_ids, seen_ids):
            continue
        info = run_with_throttle(f"https://www.youtube.com/watch?v={entry['id']}", ydl_base_options())
        if not info:
            continue
        checked += 1
        reason = reject_reason_from_detail(info)
        with raw_file.open("a", encoding="utf-8") as output:
            output.write(json.dumps(build_record(info, topic, query, reason), ensure_ascii=False) + "\n")
        seen_ids.add(entry["id"])
        passed += reason is None
    return passed, checked


def topic_name(value: str) -> str:
    """결과 파일 이름으로 쓰이므로 영문 소문자·숫자·_·-만 받는다."""
    if not TOPIC_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(f"topic은 영문 소문자·숫자·_·-만 쓴다: {value!r}")
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="유튜브 검색으로 평가셋 후보 정보를 모은다.")
    parser.add_argument("--topic", type=topic_name, required=True, help="it, culture, econ 등 결과 파일 이름")
    parser.add_argument("--query", action="append", default=[], help="검색어 (여러 번 지정 가능)")
    parser.add_argument("--queries-file", type=eval_artifact_path, help="검색어를 한 줄에 하나씩 적은 파일 (artifacts/eval-candidates 아래)")
    parser.add_argument("--per-query", type=int, default=15, help="검색어당 결과 수 (기본 15)")
    parser.add_argument("--newest-first", action="store_true", help="올해 업로드된 동영상만 검색 (2025년 영상은 관련도 검색으로 찾는다)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    queries = list(args.query)
    if args.queries_file:
        queries += [line.strip() for line in args.queries_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not queries:
        print("검색어가 없습니다.", file=sys.stderr)
        return 1
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    raw_file = RAW_DIR / f"{args.topic}.jsonl"
    excluded_ids = load_excluded_ids()
    for query in queries:
        passed, checked = collect_for_query(
            query, args.topic, args.per_query, args.newest_first, raw_file, excluded_ids
        )
        print(f"[{args.topic}] '{query}': 상세 조회 {checked}건, 조건 통과 {passed}건")
    print(f"결과: {raw_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
