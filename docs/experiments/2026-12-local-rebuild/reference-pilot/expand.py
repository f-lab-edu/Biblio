"""Prepare the answerable complement of the immutable #125 pilot."""

import sys
from collections import defaultdict
from datetime import UTC, datetime

from pilot_paths import artifact_path
from prepare import (
    BASE,
    DUMP,
    IDS,
    QUESTIONS,
    digest,
    packet,
    read_tables,
    require,
    save,
    sources,
)
from review import blind, read


def collect(pilot):
    registry = BASE / "registration.json"
    hashes = {p.name: digest(p) for p in (QUESTIONS, DUMP, registry)}
    previous = read(pilot / "manifest.json")
    require(hashes == previous["sources"], "pilot sources")
    registration = read(registry)
    videos, parts = sources(read_tables(), registration)
    require(parts == previous["parts"], "STT parts")
    selected = [
        q
        for q in read(QUESTIONS)
        if q["qid"][1:] not in IDS and q["type"] != "no_answer"
    ]
    items = [packet(q, videos, registration["videos"]) for q in selected]
    require(len(items) == len({i["qid"] for i in items}) == 166, "questions")
    require(sum(len(i["videos"]) for i in items) == 171, "pairs")
    return hashes, parts, items


def distribute(items):
    counts = defaultdict(int)
    for item in items:
        for v in item["videos"]:
            counts[v["v"]] += 1
    require(len(counts) == 26 and min(counts.values()) > 1, "video batching")
    ordered = sorted(counts, key=lambda v: (-counts[v], v))
    return {
        v: {
            "pairs": counts[v],
            "draft": "opus" if i % 4 in (0, 3) else "gemini",
            "shard": 1 + i % 2,
        }
        for i, v in enumerate(ordered)
    }


def specs(root, plan):
    for worker in ("a", "b"):
        folder = root / f"worker-{worker}"
        template = (folder / "spec.txt").read_text()
        for shard in (1, 2):
            names = sorted(v for v, info in plan.items() if info["shard"] == shard)
            count = sum(plan[v]["pairs"] for v in names)
            spec = template.replace("18개 txt", "지정된 13개 txt").replace(
                "initial.jsonl", f"initial-{shard}.jsonl"
            )
            spec = spec.replace(
                "q022,q111은 각 두 영상에서", "복수 영상 질문은 각 영상에서"
            ).replace("27줄(25문항)", f"{count}줄")
            spec += "\n지정 영상 ID 목록(각 ID에 .txt를 붙인다) " + ", ".join(names)
            spec += "\n본인 지정 영상의 모든 질문에 답하고 헤더와 결과의 (qid,v) 집합 및 줄 수를 검증한다. 완료 보고에 시작·종료 시각도 적는다."
            (folder / f"spec-{shard}.txt").write_text(spec)
        (folder / "spec.txt").unlink()


def prepare(pilot, root):
    started = datetime.now(UTC).isoformat()
    hashes, parts, items = collect(pilot)
    plan = distribute(items)
    root.mkdir()
    for name in ("inputs", "generated", "worker-a", "worker-b", "adjudication"):
        (root / name).mkdir()
    checksums = {}
    for item in items:
        path = root / "inputs" / (item["qid"] + ".json")
        save(path, item)
        checksums[item["qid"]] = digest(path)
    blind(root, checksums)
    specs(root, plan)
    save(
        root / "manifest.json",
        {
            "started": started,
            "sources": hashes,
            "parts": parts,
            "inputs": checksums,
            "plan": plan,
        },
    )
    for field in ("draft", "shard"):
        counts = defaultdict(int)
        for info in plan.values():
            counts[info[field]] += info["pairs"]
        print(field, dict(counts))


if __name__ == "__main__":
    prepare(artifact_path(sys.argv[1]), artifact_path(sys.argv[2]))
