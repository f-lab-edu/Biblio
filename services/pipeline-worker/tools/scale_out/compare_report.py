"""Summarize paired trials without mixing steady input, draining and partial trials."""
import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

import numpy as np

from .calibrate import BASE
from .compare_series import ALIASES, MIB, table
from .compare_stats import STARTUP, delivery_retry_metrics, exclusion_suffix, percentile

PER_MINUTE = 60
GAUGES = ("db_bytes", "queue_bytes", "archive_bytes", "public_bytes", "dead_tuples", "autovacuum")
READ_SQL = ("select * from pgmq.read(", "with following as materialized (")


def numeric_fields(record, prefix=""):
    for name, value in record.items():
        label = prefix + name
        if isinstance(value, dict):
            yield from numeric_fields(value, label + ".")
        elif isinstance(value, (float, int)):
            yield label, float(value)


def values(rows, field):
    return np.array([float(row[field]) for row in rows if row.get(field)])


def query_costs(folder: Path, seconds: float):
    queries = json.loads((folder / "work.json").read_text())
    lookups = [q for q in queries if q["query"].lstrip().lower().startswith(READ_SQL)]
    dispatch = [q for q in queries if "hashtext('pipeline_dispatch')" in q["query"]]
    for name, group in (("read", lookups), ("dispatch_lock", dispatch)):
        count = sum(q["calls"] for q in group)
        elapsed = sum(q["total_exec_time"] for q in group)
        yield f"sql.{name}.calls", count
        yield f"sql.{name}.ms", elapsed
        yield f"sql.{name}.calls_per_s", count/seconds
        yield f"sql.{name}.ms_per_s", elapsed/seconds
        if count:
            yield f"sql.{name}.ms_per_call", elapsed/count


def occupancy(rows):
    for name in ALIASES.values():
        if name+"_cap" not in rows[0]:
            continue
        busy = values(rows, name+"_busy")
        cap = values(rows, name+"_cap")
        yield name+".occupancy_pct", 100*np.mean(busy/cap)
        yield name+".at_limit_pct", 100*np.mean(busy >= cap)
    yield "any_idle_s", sum(any(row.get(k+"_idle") == "1" for k in ALIASES.values()) for row in rows)
    yield "db_lock_s", sum(values(rows, "blocked") > 0)
    yield "docker_max_offset_s", np.max(abs(values(rows, "docker_offset_s")))


def process_totals(rows):
    workers = [f"w{i}" for i in range(1, 5)]
    for process in [*workers, "api", "k6"]:
        present = [row for row in rows if row.get(process+"_pid")]
        if not present:
            continue
        yield process+".memory_pct_peak", max(values(present, process+"_mem_pct"))
        yield process+".peak_mib", max(values(present, process+"_rss"))/MIB
        waits = values(present, process+"_run_wait_ns")
        yield process+".run_wait_ms", np.maximum(0, np.diff(waits)).sum()/1e6
    for attr, unit, factor in (("cpu", "cpu_pct", 1), ("rss", "rss_mib", 1/MIB)):
        totals = [sum(float(row.get(k+"_"+attr) or 0) for k in workers)*factor for row in rows]
        for key, value in percentile(totals).items():
            yield f"workers.{unit}.{key}", value
        yield f"workers.{unit}.peak", max(totals)


def minute_rows(name, timeline, limit):
    for start in range(0, min(limit, len(timeline)), PER_MINUTE):
        end = min(limit, start+PER_MINUTE)
        rows = timeline[start:end]
        window = dict(trial=name, seconds=start, samples=len(rows))
        for field in GAUGES:
            window[field] = int(rows[-1][field])
            window[field+"_delta"] = int(rows[-1][field])-int(timeline[max(0, start-1)][field])
        for field in ("db_cpu", "db_mib", "waiting", "backlog", "connections", "iowait"):
            window[field+"_p50"] = np.median(values(rows, field))
            window[field+"_max"] = max(values(rows, field))
        window["completed"] = int(values(rows, "completed").sum())
        window["offered"] = int(values(rows, "offered").sum())
        yield window


def trial(folder: Path):
    result = json.loads((folder / "result.json").read_text())
    summary = json.loads((folder / "summary.json").read_text())
    with (folder / "timeline.csv").open() as stream:
        timeline = list(csv.DictReader(stream))
    config = result["args"]
    end = config["duration"] if config["rate"] else len(timeline)
    rows = timeline[STARTUP:end] if config["rate"] else timeline
    end_mono_key = "stopped_mono" if summary["timeout"] else "drained_mono"
    if "mono" in result and end_mono_key in result:
        elapsed = result[end_mono_key] - result["mono"]
    else:
        elapsed = (result["stopped"] if summary["timeout"] else result["drained"]) - result["start"]
    if "retry_summary" not in summary:
        summary = {**summary, **delivery_retry_metrics(result, folder=folder)}
    metrics = dict(numeric_fields(summary))
    metrics.update(occupancy(rows))
    metrics.update(process_totals(rows))
    metrics.update(query_costs(folder, elapsed))
    metrics["seconds"] = len(rows)
    metrics["any_idle_pct"] = 100*metrics["any_idle_s"]/len(rows)
    if config["rate"]:
        metrics["waiting_change"] = summary["q_end"] - summary["q_start"]
    metrics["input_complete"] = int(values(timeline[:end], "completed").sum())
    return metrics, minute_rows(folder.name, timeline, end)


def ranges(label, side, trials):
    groups = defaultdict(dict)
    for n, fields in trials.items():
        for key, value in fields.items():
            groups[key][f"run{n}"] = value
    for key, numbers in sorted(groups.items()):
        sample = list(numbers.values())
        yield dict(label=label, side=side, metric=key, n=len(sample), median=np.median(sample),
                   low=min(sample), high=max(sample), **numbers)


def report(labels):
    records, windows = [], []
    for label in labels:
        if not label.isalnum():
            raise ValueError("Use the alphanumeric experiment label, without a path")
        for side in ("before", "after"):
            completed = {}
            for n in range(1, 4):
                folder = BASE / f"{label}-{side}-{n}"
                if not (folder / "summary.json").is_file():
                    continue
                measures, minutes = trial(folder)
                windows.extend(minutes)
                category = label + exclusion_suffix(measures)
                if category == label:
                    completed[n] = measures
                else:
                    records.extend(ranges(category, side, {n: measures}))
            records.extend(ranges(label, side, completed))
    if not records:
        raise ValueError("Run compare_plot first to export the paired timelines")
    table(BASE / "ranges.csv", records)
    table(BASE / "minutes.csv", windows)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("labels", nargs="+")
    report(cli.parse_args().labels)
