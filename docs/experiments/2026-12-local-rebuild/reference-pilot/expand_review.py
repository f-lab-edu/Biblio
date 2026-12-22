"""Release only after both independent initial files cover every pair."""

import json
import sys

from combined import predictions
from expand_generate import groups
from pilot_paths import artifact_path
from prepare import require, save
from review import SECOND, check, read

SHARDS = (1, 2)


def validate(root, manifest, videos, phase):
    for worker in ("worker-a", "worker-b"):
        merged = []
        for n in SHARDS:
            expected = {
                (q, v)
                for v, items in videos.items()
                if manifest["plan"][v]["shard"] == n
                for q in items
            }
            path = root / worker / f"{phase}-{n}.jsonl"
            lines = path.read_text().splitlines()
            records = [json.loads(line) for line in lines]
            require(
                len(records) == len(expected)
                and {(r["qid"], r["v"]) for r in records} == expected,
                path,
            )
            merged.extend(lines)
        path = root / worker / f"{phase}.jsonl"
        body = "\n".join(merged) + "\n"
        if path.exists():
            require(path.read_text() == body, path)
        else:
            with path.open("x") as file:
                file.write(body)
    return check(root, phase, manifest["inputs"])


def release(root, manifest, videos):
    out = root / "generated"
    facts = predictions(None, out, videos)
    for n in SHARDS:
        bundle = {}
        for v, items in videos.items():
            if manifest["plan"][v]["shard"] != n:
                continue
            drafts = read(out / "draft" / (v + ".parsed.json"))
            for q in items:
                key = q + "@" + v
                bundle[key] = {"draft": drafts[q], "facts": facts[key]}
        save(root / "inputs" / f"automatic-{n}.json", bundle)
        spec = SECOND.replace("initial.jsonl", f"initial-{n}.jsonl").replace(
            "automatic.json", f"automatic-{n}.json"
        )
        spec = spec.replace("review.jsonl", f"review-{n}.jsonl").replace(
            "27줄", f"{len(bundle)}줄"
        )
        (root / f"second-{n}.txt").write_text(
            spec
            + "\n본인에게 배정된 영상만 검증한다. 각 사실의 assignment가 포함 판정이다. 시작·종료 시각을 보고한다."
        )


def run(root, mode):
    manifest = read(root / "manifest.json")
    videos = groups(root, manifest)
    hashes = validate(root, manifest, videos, "initial")
    initial = root / "initial-hashes.json"
    if initial.exists():
        require(read(initial) == hashes, "initial changed")
    else:
        require(mode == "seal", mode)
        save(initial, hashes)
    if mode == "release":
        release(root, manifest, videos)
    elif mode == "check":
        save(root / "review-hashes.json", validate(root, manifest, videos, "review"))


if __name__ == "__main__":
    run(artifact_path(sys.argv[1]), sys.argv[2])
