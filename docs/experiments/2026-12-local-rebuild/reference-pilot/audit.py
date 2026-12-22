import json
import sys
from collections import Counter, defaultdict

from generate import block
from pilot_paths import artifact_path
from prepare import digest, require, save
from review import QIDS, read


def check_prompts(root, folder, qid):
    item = read(root / "inputs" / (qid + ".json"))
    for video in item["videos"]:
        for filename in ("create-1.json", "draft.json"):
            require(block(video) in read(folder / filename)["prompt"], qid)


def summarize(root):
    totals = defaultdict(Counter)
    calls = []
    for qid in ["smoke", *QIDS]:
        folder = root / "generated" / qid
        if qid != "smoke":
            check_prompts(root, folder, qid)
        require((folder / "assigned.json").exists(), qid)
        for path in sorted(folder.glob("*.json")):
            record = read(path)
            if "argv" not in record:
                continue
            stage = path.stem.split("-")[0]
            require(record["code"] == 0, path)
            if stage == "draft":
                response = json.loads(record["stdout"])
            else:
                response = json.loads(record["stdout"].splitlines()[-1])
                require(response["type"] == "turn.completed", path)
            usage = response["usage"]
            totals[("test_" if qid == "smoke" else "") + stage].update(usage)
            calls.append(
                {
                    "qid": qid,
                    "stage": stage,
                    "usage": usage,
                    "start": record["start"],
                    "end": record["end"],
                    "estimate": record["tokens"],
                    "finish_reason": response.get("finished_reason"),
                }
            )
    return calls, totals


def audit(root):
    manifest = read(root / "manifest.json")
    for qid, h in manifest["inputs"].items():
        require(digest(root / "inputs" / (qid + ".json")) == h, qid)
    calls, totals = summarize(root)
    pilot = [c for c in calls if c["qid"] != "smoke"]
    seconds = max(c["end"] for c in pilot) - min(c["start"] for c in pilot)
    counts = Counter(c["stage"] for c in pilot)
    report = {
        "usage": totals,
        "counts": counts,
        "elapsed": seconds,
        "max_prompt_o200k": {
            s: max(c["estimate"] for c in pilot if c["stage"] == s) for s in counts
        },
    }
    print(json.dumps(report))
    report["failed_attempts"] = [
        {
            "path": str(p.relative_to(root)),
            "start": read(p)["start"],
            "end": read(p)["end"],
            "code": read(p)["code"],
        }
        for p in sorted((root / "generated").glob("*/failed/*.json"))
    ]
    report["calls"] = calls
    report["hashes"] = {
        str(p.relative_to(root)): digest(p)
        for d in ("inputs", "generated")
        for p in (root / d).rglob("*")
        if p.is_file()
    }
    save(root / "generation.json", report)


if __name__ == "__main__":
    audit(artifact_path(sys.argv[1]))
