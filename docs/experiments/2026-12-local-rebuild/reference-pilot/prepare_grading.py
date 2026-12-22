"""Prepare the fixed eval-v1 sample without exposing reviewer metadata."""

import json
import re
import sys
from collections import Counter
from pathlib import Path

from pilot_paths import artifact_path
from prepare import IDS, QUESTIONS, digest, require, save

BASE = QUESTIONS.parents[1]
RESULTS = BASE / "results"
HUMAN = RESULTS / "20261211-human-judgments.md"
ANSWERS = RESULTS / "20261211-answers-haiku.jsonl"
REFERENCES = QUESTIONS.with_name("reference_answers_full.json")
REVIEWS = QUESTIONS.with_name("reference_review_full.json")
RUBRIC = BASE / "2026-12-11-답변-품질-채점-기준.md"
GUIDE = Path(__file__).with_name("grading.md")
QIDS = ["q" + number for number in IDS]
FAITHFULNESS = "근거충실도"
LABELS = {
    "정답일치": ["맞음", "일부", "틀림", "해당없음"],
    FAITHFULNESS: ["충실", "일부없음", "많이없음", "해당없음"],
    "거절": ["answered", "partial", "refused"],
}
EXCEPTIONS = {
    ("q060", FAITHFULNESS, "일부 없음"): "일부없음",
    ("q103", "정답일치", "틀림 or 해당없음?"): None,
    ("q121", FAITHFULNESS, "충실 -> 정답일치 여부와 상반됨: 메모참고할것"): "충실",
    ("q153", "정답일치", "맞음(살짝 ref와의 차이: 메모참조)"): "맞음",
}


def human_rows():
    sections = re.split(r"^## (q\d{3}) · ", HUMAN.read_text(), flags=re.MULTILINE)
    require(sections[1::2] == QIDS, "human sample")
    for qid, section in zip(QIDS, sections[2::2], strict=True):
        blocks = re.findall(r"(^정답일치:.*?^메모:.*?)^```", section, re.MULTILINE | re.DOTALL)
        require(len(blocks) == 1, qid)
        raw = blocks[0]
        normalized = {}
        for field, line in zip(LABELS, raw.split("\n", 3)[:3], strict=True):
            name, _, value = line.partition(":")
            require(name == field, qid)
            value = value.strip()
            if value not in LABELS[field]:
                value = EXCEPTIONS[qid, field, value]
            normalized[field] = value
        yield {"qid": qid, "original_block": raw, "normalized": normalized}


def index(rows):
    indexed = {row["qid"]: row for row in rows}
    require(len(indexed) == len(rows), "duplicate qid")
    return indexed


def pick(row, *keys):
    return {key: row[key] for key in keys}


def alternative(variant):
    result = pick(variant, "video_id", "start_ms", "end_ms", "reference")
    result["facts"] = [pick(fact, "fact", "required") for fact in variant["facts"]]
    require(any(f["required"] for f in result["facts"]), result["video_id"])
    return result


def blind_item(question, answer, reference, review):
    qid = question["qid"]
    require(question["query"] == answer["query"] and not answer["error"], qid)
    variants = [alternative(v) for v in review.get("variants", [])]
    if question["type"] == "no_answer":
        require(review["status"] == "refusal_only" and not reference and not variants, qid)
    else:
        require(review["status"] in {"keep", "revise"} and variants, qid)
        require(reference["user_input"] == question["query"], qid)
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer["answer"])}
    contexts = [
        dict(pick(c, "ref", "video_id", "start_ms", "end_ms", "text"), cited=c["ref"] in cited)
        for c in answer["contexts"]
    ]
    refs = {c["ref"] for c in contexts}
    require(cited <= refs and len(refs) == len(contexts) == 5, qid)
    return {
        **pick(question, "qid", "query", "answers"),
        "reference": reference["reference"] if reference else None,
        "variants": variants,
        "response": answer["answer"],
        "contexts": contexts,
    }


def sample():
    questions = index(json.loads(QUESTIONS.read_text()))
    answers = index([json.loads(line) for line in ANSWERS.read_text().splitlines()])
    references = index(json.loads(REFERENCES.read_text()))
    reviews = index(json.loads(REVIEWS.read_text())["items"])
    require(questions.keys() == answers.keys() == reviews.keys() and len(questions) == 203, "scope")
    require(set(references) == {k for k, q in questions.items() if q["type"] != "no_answer"}, "scope")
    return [
        blind_item(questions[k], answers[k], references.get(k), reviews[k]) for k in QIDS
    ]


def main(root):
    rows = list(human_rows())
    items = sample()
    counts = Counter(len(item["variants"]) for item in items)
    require(counts == {0: 5, 1: 23, 2: 2}, counts)
    root.mkdir(parents=True)
    save(root / "human.json", rows)
    reviewed = {row["qid"]: row["normalized"].copy() for row in rows}
    require(reviewed["q103"]["정답일치"] is None, "q103 original")
    reviewed["q103"]["정답일치"] = "틀림"
    save(root / "human_reviewed.json", {
        "reference_reviewed": True,
        "decisions": [{"qid": "q103", "field": "정답일치", "label": "틀림",
                       "reason": "사용자 확정. TCP 왕복 횟수만 언급하고 이유를 설명하지 못했다."}],
        "items": reviewed,
    })
    blind = root / "blind"
    blind.mkdir()
    (blind / GUIDE.name).write_bytes(GUIDE.read_bytes())
    for item in items:
        save(blind / (item["qid"] + ".json"), item)
    paths = [QUESTIONS, ANSWERS, REFERENCES, REVIEWS, HUMAN, RUBRIC, GUIDE, Path(__file__)]
    save(root / "manifest.json", {
        "sources": {p.name: digest(p) for p in paths},
        "outputs": {str(p.relative_to(root)): digest(p) for p in sorted(root.rglob("*")) if p.is_file()},
        "labels": LABELS,
    })
    for field in LABELS:
        print(field, Counter(row["normalized"][field] for row in rows))


if __name__ == "__main__":
    main(artifact_path(sys.argv[1]))
