"""측정 스크립트가 읽고 쓰는 경로를 artifacts/load-tests 아래로 제한한다."""
from pathlib import Path

ARTIFACT_ROOT = (Path(__file__).resolve().parents[3] / "artifacts" / "load-tests").resolve()


def artifact_dir(raw_path: str) -> Path:
    """명령줄로 받은 경로를 정규화하고, artifacts/load-tests 밖이면 중단한다."""
    resolved = Path(raw_path).resolve()
    if not resolved.is_relative_to(ARTIFACT_ROOT):
        raise SystemExit(f"경로는 {ARTIFACT_ROOT} 아래여야 한다: {resolved}")
    return resolved
