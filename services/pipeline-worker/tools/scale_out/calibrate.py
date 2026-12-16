"""Produce a reproducible delay sequence from six completed real calibration runs."""
import json
from collections import Counter

import numpy as np

from .safety import OUT

BASE = OUT / "comparison"
SERVICES = ("stt", "vision", "embed")
PAIRS = [(side, n) for n in (1, 2, 3) for side in ("before", "after")]


def read_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def calibration():
    samples = {stage: [] for stage in SERVICES}
    provenance = []
    template = None
    for side, n in PAIRS:
        folder = BASE / f"real-{side}-{n}"
        summary = json.loads((folder / "result.json").read_text())
        if summary["incomplete"] or summary["acknowledged"] != 4 or summary["stuck"]:
            raise ValueError(f"Invalid calibration at {folder}")
        provider = read_lines(folder / "provider.jsonl")
        if not all(row["status"] == 200 for row in provider if row["event"] == "gemini_http"):
            raise ValueError("Calibration contains Gemini errors")
        template = template or next(row["result"] for row in provider if row["event"] == "transcript")
        events = read_lines(folder / "events.jsonl")
        for stage in SERVICES:
            durations = [e["seconds"] for e in events
                         if e["op"] == "return" and e["stage"] == stage and e["status"] == "ok"]
            if len(durations) != 4:
                raise ValueError(f"Missing {stage} samples at {folder}")
            samples[stage].extend(durations)
        provenance.append(folder.name)
    permutation = np.random.default_rng(20261215).permutation(24)
    for stage in SERVICES:
        samples[stage] = np.array(samples[stage])[permutation].tolist()
        print(stage, "n", len(samples[stage]), "p50,p95,p99", np.percentile(samples[stage], [50, 95, 99]))
    samples.update(sources=provenance, order=permutation.tolist(), transcript=template,
                   duration_ms=13779, dimensions=1024)
    (BASE / "delays.json").write_text(json.dumps(samples, ensure_ascii=False, indent=2))


def usage():
    ledger = read_lines(BASE / "budget.jsonl")
    counts = Counter(row["kind"] for row in ledger)
    spent = sum(row["usd"] for row in ledger)
    print("reserved", counts, "USD", spent, "KRW", spent*2200)
    answers = [e for side, n in PAIRS for e in read_lines(BASE / f"real-{side}-{n}/provider.jsonl")]
    billed = [e["seconds"] for e in answers if e["event"] == "stt_billed"]
    tokens = [e["usage"] for e in answers if e["event"] == "tokens"]
    prompt = sum(e["promptTokenCount"] for e in tokens)
    output = sum(e["totalTokenCount"] - e["promptTokenCount"] for e in tokens)
    print("seconds", sum(billed), "tokens", prompt, output)
    if len(billed) != counts["stt"] or len(tokens) != counts["vision"]:
        raise ValueError("Check outstanding requests and apply reserved unit cost for missing usage")
    ai = sum(billed)*.016/60 + (prompt*.30 + output*2.50)/1e6
    storage = spent - counts["stt"]*.016 - counts["vision"]*.043008
    print("AI KRW", ai*2200, "incl. storage allocation KRW", (ai+storage)*2200)


if __name__ == "__main__":
    calibration()
    usage()
