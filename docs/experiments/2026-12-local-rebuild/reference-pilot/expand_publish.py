"""Publish the original pilot and the reviewed complement as a separate dataset."""

import csv
import json
import sys
from collections import Counter
from pathlib import Path

from combined import predictions
from expand_generate import groups
from expand_review import SHARDS, validate
from prepare import BASE, QUESTIONS, digest, read_tables, require, save, sources
from publish import candidate, sample
from review import read


def check_source(items, root):
    registry = read(BASE / "registration.json")
    videos, parts = sources(read_tables(), registry)
    require(parts == read(root / "manifest.json")["parts"], "STT hashes")
    questions = {q["qid"]: q for q in read(QUESTIONS)}
    evidence_count = 0
    for item in items:
        q = questions[item["qid"]]
        require(
            (q["type"] == "no_answer") == (item["status"] == "refusal_only"), q["qid"]
        )
        for option, answer in zip(item.get("variants", []), q["answers"], strict=True):
            for field in ("v", "video_id", "start_ms", "end_ms"):
                require(option[field] == answer[field], (q["qid"], field))
            rows = videos[answer["video_id"]]["rows"]
            for fact in option["facts"]:
                require(fact["evidence"] and fact["fact"].strip(), q["qid"])
                for ref in fact["evidence"]:
                    index, start, end, text = rows[ref["index"]]
                    outside = end <= answer["start_ms"] or start >= answer["end_ms"]
                    require(
                        (index, start, end, text, outside)
                        == tuple(
                            ref[k]
                            for k in ("index", "start_ms", "end_ms", "text", "outside")
                        ),
                        (q["qid"], index),
                    )
                    evidence_count += 1
    print("verified evidence", evidence_count)


DECISIONS = Path(__file__).with_name("expand-decisions.psv")
EVAL = QUESTIONS.parent


def index_reviews(root, worker, phase):
    path = root / worker / (phase + ".jsonl")
    return {
        r["qid"] + "@" + r["v"]: r
        for r in map(json.loads, path.read_text().splitlines())
    }


def complete(row):
    value = row["complete"]
    if isinstance(value, bool):
        return value
    label = value.split(":")[0]
    require(label in {"완전", "부분 완전", "불완전"}, value)
    return label == "완전"


def verify(root, manifest):
    require(digest(QUESTIONS) == manifest["sources"][QUESTIONS.name], "questions")
    videos = groups(root, manifest)
    for phase in ("initial", "review"):
        require(
            validate(root, manifest, videos, phase)
            == read(root / (phase + "-hashes.json")),
            phase,
        )
    out = root / "generated"
    facts = predictions(None, out, videos)
    bundle = {}
    for n in SHARDS:
        batch = read(root / "inputs" / f"automatic-{n}.json")
        require(not bundle.keys() & batch.keys(), n)
        bundle.update(batch)
    require(facts.keys() == bundle.keys(), "automatic pairs")
    for key, row in bundle.items():
        q, v = key.split("@")
        require(
            row["draft"] == read(out / "draft" / (v + ".parsed.json"))[q]
            and row["facts"] == facts[key],
            key,
        )
    return bundle


def variant(video, decision, record, reviews, model):
    key = decision["qid"] + "@" + video["v"]
    (draft,) = record["draft"]["answers"]
    action = decision["action"]
    require(action in {"keep", "revise", "hold"}, key)
    result = candidate(video, decision, draft)
    require(any(f["required"] for f in result["facts"]), key)
    if action == "hold":
        result["reference"] = None
    result.update(
        action=action,
        draft_provider=model,
        intent_clear=[r[key]["clear"] for r in reviews[:2]],
        draft_complete=[complete(r[key]) for r in reviews[2:]],
    )
    return result


def expand(root):
    manifest = read(root / "manifest.json")
    bundle = verify(root, manifest)
    reviews = [
        index_reviews(root, w, p)
        for p in ("initial", "review")
        for w in ("worker-a", "worker-b")
    ]
    with DECISIONS.open() as file:
        rows = list(csv.DictReader(file, delimiter="|"))
    decisions = {d["qid"] + "@" + d["v"]: d for d in rows}
    require(
        len(rows) == len(decisions) and decisions.keys() == bundle.keys(), "decisions"
    )
    items = []
    answers = []
    for q in manifest["inputs"]:
        item = read(root / "inputs" / (q + ".json"))
        variants = []
        for video in item["videos"]:
            v = video["v"]
            key = q + "@" + v
            variants.append(
                variant(
                    video,
                    decisions[key],
                    bundle[key],
                    reviews,
                    manifest["plan"][v]["draft"],
                )
            )
        actions = {r["action"] for r in variants}
        status = next(s for s in ("hold", "revise", "keep") if s in actions)
        issues = [r["reason"] for r in variants if r["action"] == "hold"]
        if any(v["reason"] == "source_conflict" for v in variants):
            issues.append("source_conflict")
        if q == "q190":
            issues.append("auto_dubbing_unclear_term")
        if status != "hold":
            answers.append(sample(item, variants[0]))
        items.append(
            {"qid": q, "status": status, "issues": issues, "variants": variants}
        )
    return items, answers


def preserve(path, record):
    if path.exists():
        require(read(path) == record, path)
    else:
        save(path, record)


def combine(pilot, items, answers):
    for name in ("reference_review.json", "reference_answers.json"):
        require(digest(pilot / "adjudication" / name) == digest(EVAL / name), name)
    all_items = items + read(EVAL / "reference_review.json")["items"]
    all_answers = answers + read(EVAL / "reference_answers.json")
    resolved = next(r for r in all_items if r["qid"] == "q111")
    require(resolved["status"] == "hold", "q111 pilot status")
    resolved.update(status="revise", issues=[])
    for option in resolved["variants"]:
        option["reason"] = (
            "사람 검토로 아인슈타인의 빛 입자 가정과 광전 효과의 관계까지로 범위를 확정했다."
        )
    resolved["variants"][0]["reference"] = (
        "아인슈타인은 빛을 파동으로만 생각해서는 광전 효과를 설명하기 어려웠기 때문에, 빛이 광자라는 입자로 이루어져 있다고 가정할 것을 제안했습니다. 이 가정을 통해 광전 효과를 설명할 수 있었습니다."
    )
    all_answers.append(
        sample(read(pilot / "inputs/q111.json"), resolved["variants"][0])
    )
    questions = {q["qid"]: q for q in read(QUESTIONS)}
    seen = {r["qid"] for r in all_items}
    require(
        len(seen) == len(all_items) and seen <= questions.keys(), "question coverage"
    )
    for qid in questions.keys() - seen:
        require(questions[qid]["type"] == "no_answer", qid)
        all_items.append({"qid": qid, "status": "refusal_only"})
    eligible = {r["qid"] for r in all_items if r["status"] in {"keep", "revise"}}
    require(
        len(eligible) == len(all_answers)
        and eligible == {s["qid"] for s in all_answers},
        "samples",
    )
    for row in all_answers:
        q = questions[row["qid"]]
        require(
            q["query"] == row["user_input"]
            and q["answers"]
            and row["reference"]
            and row["reference_contexts"],
            row["qid"],
        )
    return [sorted(rows, key=lambda r: r["qid"]) for rows in (all_items, all_answers)]


def main(pilot, root, target):
    items, answers = expand(root)
    variants = [v for r in items for v in r["variants"]]
    print("expanded", Counter(r["status"] for r in items))
    print(
        "outside",
        [
            r["qid"]
            for r in items
            if r["status"] != "hold"
            and any(v["outside_required"] for v in r["variants"])
        ],
    )
    for field in ("intent_clear", "draft_complete"):
        print(field, Counter(tuple(v[field]) for v in variants))
    print(
        "both complete revised",
        [
            r["qid"]
            for r in items
            for v in r["variants"]
            if all(v["draft_complete"]) and v["action"] == "revise"
        ],
    )
    print(Counter((v["draft_provider"], v["action"]) for v in variants))
    items, answers = combine(pilot, items, answers)
    check_source(items, root)
    for item in items:
        if item["status"] == "hold":
            for option in item["variants"]:
                option["reference"] = None
    print("combined", Counter(r["status"] for r in items))
    report = {
        "run_id": root.name,
        "pilot": pilot.name,
        "scope": "eval-v1",
        "decisions_sha256": digest(DECISIONS),
        "items": items,
    }
    preserve(target / "reference_review_full.json", report)
    preserve(target / "reference_answers_full.json", answers)


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
