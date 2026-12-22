"""Summarize a finished live burst from its logs without connecting to PostgreSQL."""
import argparse
import json
import math
from collections import Counter, defaultdict
from statistics import median

from .burst import read_events
from .safety import OUT


def sampled_backlog(folder, result):
    start = result["ingress"]["start"]
    peaks = Counter()
    milestones = {}
    samples = 0
    with (folder / "progress.jsonl").open() as stream:
        for line in stream:
            sample = json.loads(line)
            samples += 1
            peaks |= Counter(sample["depth"])
            for level in (50, 90, 95, 99):
                if sample["ready"] * 100 >= result["count"] * level:
                    milestones.setdefault(level, round(sample["t"] - start, 3))
    return dict(samples=samples, peak_depth=peaks, ready_percent_observed_seconds=milestones)


def dispatch_times(folder):
    # A SIGKILL may leave a start without an end. A retry may use a different PID.
    started = {}
    elapsed = defaultdict(list)
    for event in read_events(folder):
        if event["op"] not in {"start", "end"}:
            continue
        key = event["pid"], event["stage"], event["key"]
        if event["op"] == "start":
            if key in started:
                raise ValueError(f"Concurrent duplicate dispatch {key}")
            started[key] = event["t"]
        else:
            elapsed[event["stage"]].append((event["t"] - started.pop(key)) * 1000)
    timings = {}
    for stage, values in elapsed.items():
        values.sort()
        timings[stage] = dict(
            pairs=len(values), median_ms=round(median(values), 2),
            p95_ms=round(values[math.ceil(0.95 * len(values)) - 1], 2),
        )
    return dict(dispatch=timings, unmatched_starts=Counter(stage for _, stage, _ in started))


def summarize(name):
    folder = OUT / name
    log = OUT / f"{name}.log"
    if folder.resolve() != folder or folder.parent != OUT or log.resolve() != log:
        raise ValueError("Expected one local experiment name")
    with log.open() as stream:
        [result] = [json.loads(line) for line in stream if line.startswith('{"count":')]
    if not result.get("live") or result["ready"] != result["count"]:
        raise ValueError("Expected a completed live burst")
    return dict(name=name, **sampled_backlog(folder, result), **dispatch_times(folder))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="+")
    for experiment in parser.parse_args().names:
        print(json.dumps(summarize(experiment)))
