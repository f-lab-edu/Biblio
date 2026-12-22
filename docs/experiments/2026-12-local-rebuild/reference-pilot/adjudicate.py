"""Export aligned decisions and a separate review packet. Run from repository root."""

import json
import sys
from pathlib import Path

from compare_grading import compare
from pilot_paths import artifact_path, output_path
from prepare import DUMP, digest, read_tables, require, save
from prepare_grading import ANSWERS

PROMPT = Path("services/search-service/src/services/prompt_builder.py")


def read_json(path):
    return json.loads(path.read_text())


def decisions(comparison, labels, overrides):
    result = {}
    pending = []
    for qid, fields in comparison["items"].items():
        result[qid] = {}
        for field, item in fields.items():
            key = f"{qid}/{field}"
            if key in overrides:
                decision = overrides[key]
                require(
                    decision["label"] in labels[field] and decision["reason"].strip(),
                    key,
                )
                record = {**decision, "status": "reviewed"}
            elif item["review"]:
                pending.append(key)
                record = {"label": None, "status": "pending", "reason": item["review"]}
            else:
                record = {
                    "label": item["votes"]["human"],
                    "status": "agreement",
                    "reason": "세 판정 일치, AI 두 명 모두 high, 사람 보류 표시 없음",
                }
            result[qid][field] = record
    require(
        all(k in {f"{q}/{f}" for q in result for f in labels} for k in overrides),
        "unknown key",
    )
    return {"items": result, "pending": pending}


def review_packet(root, comparison, pending):
    titles = {r["id"]: r["title"] for r in read_tables()["video"]}
    workers = {
        k: {
            v["qid"]: v
            for v in map(
                json.loads, (root / k / "initial.jsonl").read_text().splitlines()
            )
        }
        for k in ("a", "b")
    }
    original = {r["qid"]: r["original_block"] for r in read_json(root / "human.json")}
    title_map = {}
    packets = {}
    for qid, fields in comparison["items"].items():
        sample = read_json(root / "blind" / f"{qid}.json")
        for chunk in sample["contexts"]:
            title_map[chunk["video_id"]] = titles[chunk["video_id"]]
            chunk["backup_title"] = titles[chunk["video_id"]]
        if any(f"{qid}/{field}" in pending for field in fields):
            packets[qid] = {
                "sample": sample,
                "human_original": original[qid],
                "comparison": fields,
                "ai": {k: rows[qid] for k, rows in workers.items()},
            }
    return {"backup_titles": title_map, "review": packets, "dump_sha256": digest(DUMP)}


def export(root, output, overrides):
    comparison = compare(root)
    require(comparison == read_json(root / "comparison.json"), "comparison changed")
    manifest = read_json(root / "manifest.json")
    require(digest(ANSWERS) == manifest["sources"][ANSWERS.name], "source changed")
    versions = {
        row["prompt_version"]
        for row in map(json.loads, ANSWERS.read_text().splitlines())
        if row["qid"] in comparison["items"]
    }
    require(versions == {digest(PROMPT)[:12]}, versions)
    result = decisions(comparison, manifest["labels"], overrides)
    packet = review_packet(root, comparison, result["pending"])
    output.mkdir()
    save(output / "review.json", packet)
    save(
        output / "decisions.json",
        {**result, "comparison_sha256": digest(root / "comparison.json")},
    )


if __name__ == "__main__":
    export(
        artifact_path(sys.argv[1]),
        output_path(sys.argv[2]),
        read_json(artifact_path(sys.argv[3])) if len(sys.argv) > 3 else {},
    )
