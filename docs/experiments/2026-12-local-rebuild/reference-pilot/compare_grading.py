"""Compare preserved independent runs and export item-level review decisions."""

import json
import sys
from collections import Counter
from itertools import combinations

from pilot_paths import artifact_path, descendant, output_path
from prepare import digest, require, save

RATERS = ("human", "a", "b")
GROUPS = [*combinations(RATERS, 2), RATERS]


def load_worker(path, qids, labels):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    require(len(rows) == len(qids) and {r["qid"] for r in rows} == qids, path)
    for row in rows:
        for field, allowed in labels.items():
            value = row[field]
            confidence = value["confidence"]
            require(confidence in ("high", "low", "hold"), row)
            require((value["label"] is None) == (confidence == "hold"), row)
            require(value["label"] in [*allowed, None] and value["reason"].strip(), row)
            require(isinstance(value["refs"], list) and set(value["refs"]) <= set(range(1, 6)), row)
    return {r["qid"]: r for r in rows}


def compare_field(human, workers, qid, field, counters):
    ratings = {name: rows[qid][field] for name, rows in workers.items()}
    votes = {"human": human, **{k: v["label"] for k, v in ratings.items()}}
    for group in GROUPS:
        values = [votes[k] for k in group]
        counts = counters["+".join(group)]
        if None in values:
            counts["excluded"] += 1
        else:
            counts["compared"] += 1
            counts["agree"] += int(len(set(values)) == 1)
    flags = [k for k, v in ratings.items() if v["confidence"] != "high"]
    if None in votes.values():
        flags.append("hold")
    elif len(set(votes.values())) > 1:
        flags.append("disagreement")
        if votes["a"] == votes["b"]:
            flags.append("both_differ_from_human")
    return {"votes": votes, "review": flags}


def compare(root):
    manifest = json.loads((root / "manifest.json").read_text())
    for name, expected in manifest["outputs"].items():
        require(digest(descendant(root, name)) == expected, name)
    human = json.loads((root / "human_reviewed.json").read_text())["items"]
    labels = manifest["labels"]
    paths = {k: root / k / "initial.jsonl" for k in RATERS[1:]}
    workers = {k: load_worker(p, set(human), labels) for k, p in paths.items()}
    counts = {
        f: {"+".join(g): Counter(agree=0, compared=0, excluded=0) for g in GROUPS}
        for f in labels
    }
    items = {
        qid: {
            f: compare_field(row[f], workers, qid, f, counts[f]) for f in labels
        }
        for qid, row in human.items()
    }
    return {
        "sha256": {k: digest(p) for k, p in paths.items()},
        "agreement": counts,
        "items": items,
    }


if __name__ == "__main__":
    save(output_path(sys.argv[2]), compare(artifact_path(sys.argv[1])))
