"""평가셋 영상을 로컬 core-api에 LOCAL_FILE로 등록하고 파이프라인 처리가 끝날 때까지 기다린다.

사용법:
    python register_eval_videos.py --pilot                 # selected_30.json 의 pilot 2편만
    python register_eval_videos.py                         # 본편 30편 전부 (끝난 편은 건너뜀)
    python register_eval_videos.py --only osv2csoHVAo      # 특정 편만
    python register_eval_videos.py --signed-url-check      # 영상 행 하나를 만들어 서명 URL만 확인하고 지운다

흐름 (한 편씩 순서대로)
1. 평가용 계정으로 로그인한다. 계정이 없으면 가입한다. 계정 정보는 ~/.config/biblio-local/eval_account.json.
2. 프로젝트 이름(--project-title)으로 프로젝트를 찾고, 없으면 만든다.
3. POST /projects/{id}/videos (LOCAL_FILE, .mp4) 로 영상 행과 저장 경로를 만든다.
4. 서명 URL로 다시 올리지 않고, 같은 버킷 안에서 eval-candidates/<id>.mp4 를 저장 경로로 복사한다.
5. POST /videos/{id}/complete 로 처리를 시작하고, READY 또는 FAILED가 될 때까지 상태를 확인한다.
상태 파일(registration.json)에 편마다 video_id와 결과를 남겨, 다시 실행하면 끝난 편은 건너뛴다.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path

from yt_common import OUTPUT_DIR, eval_artifact_path, require_youtube_id

DEFAULT_SELECTION = OUTPUT_DIR / "selected_30.json"
DEFAULT_STATE = OUTPUT_DIR / "registration.json"
ACCOUNT_FILE = Path.home() / ".config/biblio-local/eval_account.json"
API_BASE = "http://localhost:8080/api/v1"
BUCKET = "biblio-perf-ed2d3cb0-video"
AUTH_COOKIE_NAME = "biblio_access_token"
TERMINAL_STATUSES = {"READY", "FAILED"}
POLL_INTERVAL_SEC = 30
POLL_TIMEOUT_SEC = 3 * 60 * 60
# core-api가 돌려주는 저장 경로: 영문·숫자·_·.·/·- 로만 이뤄지고 -로 시작하지 않는다
STORAGE_PATH_PATTERN = re.compile(r"\w[\w./-]*", re.ASCII)


class ApiCallError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status


@dataclass
class ApiClient:
    base_url: str
    token: str | None = None

    def call(self, method: str, path: str, payload: dict | None = None) -> dict | list:
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read().decode()
        except urllib.error.HTTPError as exc:
            raise ApiCallError(exc.code, exc.read().decode(errors="replace")) from exc
        return json.loads(body) if body else {}

    def login_or_signup(self, email: str, password: str) -> None:
        """로그인 쿠키의 토큰을 Bearer 토큰으로 쓴다(쿠키 인증은 CSRF 헤더가 필요해서)."""
        try:
            self.token = self._auth_token("/auth/login", email, password)
        except ApiCallError as exc:
            if exc.status not in (401, 404):
                raise
            self.token = self._auth_token("/auth/signup", email, password)

    def _auth_token(self, path: str, email: str, password: str) -> str:
        jar = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"email": email, "password": password}).encode()
        request = urllib.request.Request(
            self.base_url + path, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            opener.open(request, timeout=60).read()
        except urllib.error.HTTPError as exc:
            raise ApiCallError(exc.code, exc.read().decode(errors="replace")) from exc
        for cookie in jar:
            if cookie.name == AUTH_COOKIE_NAME:
                return cookie.value
        raise RuntimeError(f"{path} 응답에 {AUTH_COOKIE_NAME} 쿠키가 없습니다: {[c.name for c in jar]}")


def load_account() -> tuple[str, str]:
    if ACCOUNT_FILE.exists():
        account = json.loads(ACCOUNT_FILE.read_text())
        return account["email"], account["password"]
    account = {"email": "eval-v1@biblio-eval.dev", "password": secrets.token_urlsafe(24)}
    ACCOUNT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACCOUNT_FILE.write_text(json.dumps(account))
    ACCOUNT_FILE.chmod(0o600)
    return account["email"], account["password"]


def find_or_create_project(client: ApiClient, title: str) -> str:
    for project in client.call("GET", "/projects"):
        if project["title"] == title:
            return project["id"]
    return client.call("POST", "/projects", {"title": title})["id"]


def require_storage_path(storage_path: str) -> str:
    """API 응답의 저장 경로가 gcloud 인자로 넣어도 되는 형식인지 확인한다."""
    if not STORAGE_PATH_PATTERN.fullmatch(storage_path) or ".." in storage_path.split("/"):
        raise ValueError(f"저장 경로 형식이 아니다: {storage_path!r}")
    return storage_path


def copy_into_storage_path(youtube_id: str, storage_path: str) -> None:
    youtube_id = require_youtube_id(youtube_id)
    storage_path = require_storage_path(storage_path)
    source = f"gs://{BUCKET}/eval-candidates/{youtube_id}.mp4"
    target = f"gs://{BUCKET}/{storage_path}"
    subprocess.run(["gcloud", "storage", "cp", source, target, "--quiet"], check=True)


def wait_until_terminal(client: ApiClient, video_id: str) -> dict:
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    last_status = None
    while time.monotonic() < deadline:
        video = client.call("GET", f"/videos/{video_id}")
        if video["status"] != last_status:
            log(f"  상태 {video['status']}")
            last_status = video["status"]
        if video["status"] in TERMINAL_STATUSES:
            return video
        time.sleep(POLL_INTERVAL_SEC)
    raise TimeoutError(f"{video_id}: {POLL_TIMEOUT_SEC}초 안에 끝나지 않았습니다.")


def submit_one(client: ApiClient, project_id: str, item: dict) -> dict:
    """Create the video row, copy the file into its storage path, and start processing."""
    created = client.call(
        "POST",
        f"/projects/{project_id}/videos",
        {"title": item["title"][:255], "category": item["biblio_category"],
         "input_type": "LOCAL_FILE", "extension": ".mp4"},
    )
    video_id = created["video_id"]
    storage_path = client.call("GET", f"/videos/{video_id}")["storage_path"]
    log(f"  video_id={video_id} 저장 경로={storage_path}")
    copy_into_storage_path(item["video_id"], storage_path)
    client.call("POST", f"/videos/{video_id}/complete", {})
    return {"video_id": video_id, "status": "SUBMITTED", "submitted_at": now_iso()}


def finished_record(record: dict, video: dict) -> dict:
    return {**record, "status": video["status"],
            "failed_stage": video.get("failed_stage"), "failure_code": video.get("failure_code"),
            "finished_at": now_iso()}


def register_one(client: ApiClient, project_id: str, item: dict) -> dict:
    record = submit_one(client, project_id, item)
    started = time.monotonic()
    video = wait_until_terminal(client, record["video_id"])
    return {**finished_record(record, video), "elapsed_sec": round(time.monotonic() - started)}


def submit_pending(client: ApiClient, project_id: str, items: list[dict], state: dict, state_path: Path) -> None:
    """Submit every selected video that has no row yet. Existing rows are left as they are."""
    for item in items:
        youtube_id = item["video_id"]
        if state["videos"].get(youtube_id, {}).get("video_id"):
            continue
        log(f"{youtube_id}: 등록 ({item['duration_sec']}초) {item['title'][:40]}")
        state["videos"][youtube_id] = submit_one(client, project_id, item)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def wait_all(client: ApiClient, items: list[dict], state: dict, state_path: Path) -> list[str]:
    """Poll every selected video until all are READY or FAILED. Return the failed YouTube ids."""
    pending = {item["video_id"] for item in items
               if state["videos"].get(item["video_id"], {}).get("status") not in TERMINAL_STATUSES}
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    while pending and time.monotonic() < deadline:
        for youtube_id in sorted(pending):
            record = state["videos"][youtube_id]
            video = client.call("GET", f"/videos/{record['video_id']}")
            if video["status"] in TERMINAL_STATUSES:
                state["videos"][youtube_id] = finished_record(record, video)
                pending.discard(youtube_id)
                log(f"{youtube_id}: {video['status']} (남은 {len(pending)}편)")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
        if pending:
            time.sleep(POLL_INTERVAL_SEC)
    if pending:
        raise TimeoutError(f"{POLL_TIMEOUT_SEC}초 안에 끝나지 않은 영상: {sorted(pending)}")
    return [item["video_id"] for item in items if state["videos"][item["video_id"]]["status"] == "FAILED"]


def signed_url_check(client: ApiClient, project_id: str) -> None:
    created = client.call(
        "POST", f"/projects/{project_id}/videos",
        {"title": "signed-url-check", "category": "GENERAL", "input_type": "LOCAL_FILE", "extension": ".mp4"},
    )
    ok = created.get("signed_url", "").startswith("https://")
    log(f"서명 URL 생성: {'성공' if ok else '실패'} (video_id={created['video_id']})")
    client.call("DELETE", f"/videos/{created['video_id']}")
    log("시험용 영상 행 삭제 요청 완료")
    if not ok:
        sys.exit(1)


def select_items(selection: dict, args: argparse.Namespace) -> list[dict]:
    items = selection["videos"]
    if args.pilot:
        return [item for item in items if item["pilot"]]
    if args.only:
        wanted = set(args.only.split(","))
        return [item for item in items + selection["spares"] if item["video_id"] in wanted]
    return items


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selection", default=str(DEFAULT_SELECTION))
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--project-title", default="eval-v1")
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--only")
    parser.add_argument("--signed-url-check", action="store_true")
    parser.add_argument("--batch", action="store_true",
                        help="선택한 영상을 모두 등록한 뒤 한꺼번에 기다린다. 파이프라인이 병렬로 처리한다.")
    args = parser.parse_args()

    client = ApiClient(API_BASE)
    client.login_or_signup(*load_account())
    project_id = find_or_create_project(client, args.project_title)
    log(f"프로젝트 {args.project_title} = {project_id}")
    if args.signed_url_check:
        signed_url_check(client, project_id)
        return

    state_path = eval_artifact_path(args.state)
    selection_path = eval_artifact_path(args.selection)
    state = json.loads(state_path.read_text()) if state_path.exists() else {"project_id": project_id, "videos": {}}
    items = select_items(json.loads(selection_path.read_text()), args)
    if args.batch:
        submit_pending(client, project_id, items, state, state_path)
        failed = wait_all(client, items, state, state_path)
        log(f"완료: {len(items) - len(failed)}편 READY, {len(failed)}편 FAILED {failed}")
        sys.exit(2 if failed else 0)
    for item in items:
        youtube_id = item["video_id"]
        if state["videos"].get(youtube_id, {}).get("status") == "READY":
            log(f"{youtube_id}: 이미 READY, 건너뜀")
            continue
        log(f"{youtube_id}: 등록 시작 ({item['duration_sec']}초) {item['title'][:40]}")
        state["videos"][youtube_id] = register_one(client, project_id, item)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
        log(f"{youtube_id}: {state['videos'][youtube_id]}")
        if state["videos"][youtube_id]["status"] == "FAILED":
            log("FAILED가 나와 멈춥니다. 원인을 확인한 뒤 다시 실행하세요.")
            sys.exit(2)


if __name__ == "__main__":
    main()
