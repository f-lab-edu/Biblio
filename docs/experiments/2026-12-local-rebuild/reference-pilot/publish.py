import csv
import sys
from collections import defaultdict
from pathlib import Path

from prepare import IDS, QUESTIONS, digest, require, save
from review import check, read

LABELS = {
    "U": "추출 근거 초과",
    "M": "추출 누락",
    "P": "필수 범위 과다",
    "D": "초안 설명 누락",
    "E": "초안 과장",
}


def verify(root):
    require(check(root, "initial") == read(root / "initial-hashes.json"), "initial")
    require(check(root, "review") == read(root / "review-hashes.json"), "review")
    require(
        digest(QUESTIONS) == read(root / "manifest.json")["sources"]["questions.json"],
        "questions",
    )
    for filename, h in read(root / "generation.json")["hashes"].items():
        require(digest(root / filename) == h, filename)
    require(
        digest(root / "inputs/automatic.json")
        == (root / "automatic.sha256").read_text().split()[0],
        "bundle",
    )


def evidence(video, claim):
    numbers, text = claim.split(" ", 1)
    ids = list(map(int, numbers.removeprefix("?").split(",")))
    rows = []
    for i in ids:
        index, start, end, source = video["rows"][i]
        require(index == i and start < end and text.strip(), claim)
        rows.append(
            {
                "index": i,
                "start_ms": start,
                "end_ms": end,
                "text": source,
                "outside": i not in video["hits"],
            }
        )
    return {"fact": text, "required": not numbers.startswith("?"), "evidence": rows}


def candidate(video, decision, draft):
    require(video["v"] == draft["v"] == decision["v"], decision)
    facts = [evidence(video, c) for c in decision["claims"].split("§")]
    reference = " ".join(f["fact"] for f in facts)
    if decision["action"] == "keep":
        reference = draft["reference"]
    return {
        "v": video["v"],
        "video_id": video["video_id"],
        "start_ms": video["start_ms"],
        "end_ms": video["end_ms"],
        "reference": reference,
        "facts": facts,
        "reason": decision["reason"],
        "outside_required": any(
            r["outside"] for f in facts if f["required"] for r in f["evidence"]
        ),
    }


def adjudicate(item, decisions, auto):
    qid = item["qid"]
    if not decisions:
        require(not item["videos"] and qid[1:] in IDS[-5:], qid)
        return {"qid": qid, "status": "refusal_only"}, None
    (status,) = {d["action"] for d in decisions}
    require(status in {"keep", "revise", "hold"}, qid)
    variants = [
        candidate(v, d, o)
        for v, d, o in zip(
            item["videos"], decisions, auto[qid]["answer"]["answers"], strict=True
        )
    ]
    issues = sorted(set("".join(d["issues"] for d in decisions)))
    review = {
        "qid": qid,
        "status": status,
        "issues": [LABELS[i] for i in issues],
        "variants": variants,
    }
    if status == "hold":
        return review, None
    return review, sample(item, variants[0])


def sample(item, first):
    sources = {r["index"]: r["text"] for f in first["facts"] for r in f["evidence"]}
    return {
        "qid": item["qid"],
        "user_input": item["query"],
        "reference": first["reference"],
        "reference_contexts": [sources[i] for i in sorted(sources)],
    }


def publish(root, target, decisions_file):
    verify(root)
    auto = read(root / "inputs/automatic.json")
    grouped = defaultdict(list)
    with decisions_file.open() as file:
        for d in csv.DictReader(file, delimiter="|"):
            grouped[d["qid"]].append(d)
    require(grouped.keys() == auto.keys(), "scope")
    reviews = []
    answers = []
    for number in IDS:
        qid = "q" + number
        item = read(root / "inputs" / (qid + ".json"))
        review, answer = adjudicate(item, grouped[qid], auto)
        reviews.append(review)
        if answer:
            answers.append(answer)
    report = {
        "run_id": root.name,
        "scope": "eval-v1 pilot 30",
        "decisions_sha256": digest(decisions_file),
        "items": reviews,
    }
    target.mkdir(exist_ok=True)
    save(target / "reference_review.json", report)
    save(target / "reference_answers.json", answers)


if __name__ == "__main__":
    publish(*map(Path, sys.argv[1:]))
