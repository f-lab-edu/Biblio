"""Summaries keep run-to-run variation separate from pooled per-request tests."""
import json
from collections import Counter, defaultdict

import numpy as np
from scipy.stats import mannwhitneyu

from . import burst
from .compare_series import ALIASES, MIB, export

STARTUP = 30
EDGE_WINDOW = 30
ADAPTER_STAGES = ("stt", "vision", "embed")


def _normalize_counts(mapping):
    if not isinstance(mapping, dict):
        return {}
    return {key: int(value or 0) for key, value in mapping.items()}


def delivery_retry_metrics(result, folder=None):
    """Separate published attempt_count, same-receipt read_ct redeliveries, handoffs, and repeated calls."""
    raw_published = result.get("published_attempts")
    if raw_published is None:
        raw_published = result.get("attempts")
    published_attempts = _normalize_counts(raw_published)
    repeated = _normalize_counts(result.get("repeated"))

    raw_redeliveries = result.get("redeliveries")
    redeliveries = None if raw_redeliveries is None else _normalize_counts(raw_redeliveries)

    raw_handoffs = result.get("handoffs")
    if raw_handoffs is not None:
        handoffs = _normalize_counts(raw_handoffs)
    elif folder is not None and (folder / "events.jsonl").is_file():
        kills_copy = [dict(kill) for kill in (result.get("kills") or [])]
        handoffs = _normalize_counts(burst.analyze(folder, kills_copy)["handoffs"])
    else:
        handoffs = {}

    pending_handoffs = _normalize_counts(result.get("pending_handoffs"))

    queue_repeated = {stage: count for stage, count in repeated.items() if stage in ALIASES}
    adapter_repeated = {stage: count for stage, count in repeated.items() if stage in ADAPTER_STAGES}
    queue_handoffs = {stage: count for stage, count in handoffs.items() if stage in ALIASES}

    retry_summary = {
        "published_attempts_total": sum(published_attempts.values()),
        "interrupted_handoffs_total": sum(queue_handoffs.values()),
        "pending_handoffs_total": sum(pending_handoffs.values()),
        "repeated_stage_calls_total": sum(queue_repeated.values()),
        "repeated_adapter_calls_total": sum(adapter_repeated.values()),
    }
    if redeliveries is not None:
        retry_summary["same_receipt_redeliveries_total"] = sum(redeliveries.values())
        retry_summary["delivery_retries_total"] = (
            retry_summary["published_attempts_total"]
            + retry_summary["same_receipt_redeliveries_total"]
        )

    return dict(
        attempts=published_attempts,
        published_attempts=published_attempts,
        redeliveries=redeliveries,
        handoffs=handoffs,
        pending_handoffs=pending_handoffs,
        repeats=repeated,
        retry_summary=retry_summary,
    )


def exclusion_suffix(summary):
    if summary["timeout"]:
        return "_partial"
    if not summary.get("generator_ok", True):
        return "_invalid_load"
    return ""


def percentile(values):
    if not len(values):
        return {}
    return {f"p{p}": float(v) for p, v in zip([50, 95, 99], np.percentile(values, [50, 95, 99]), strict=True)}


def describe(rows, key):
    values = [row[key] for row in rows if key in row]
    return dict(n=len(values), **percentile(values), max=max(values, default=None))


def slope(rows, key):
    return float(np.polyfit([r["second"] for r in rows], [float(r[key]) for r in rows], 1)[0])


def rate_metrics(result, start, rows, requests):
    seconds = result["args"]["duration"]
    window = rows[STARTUP:seconds]
    end = start + seconds
    done = [v["t"] for v in result["terminal"].values() if v["status"] == "READY"]
    goodput = sum(start+STARTUP <= t < end for t in done)/(seconds-STARTUP)
    wait = max(0, result.get("drained", result.get("stopped", end)) - end)
    extra = sum(t >= end for t in done)
    expected = result["args"]["count"]
    launch = [1000*(r["start"]-r["due"]) for r in requests]
    wall_launch = [1000*(r["wall_start"]-r["due"]) for r in requests]
    wall_ready = [r["wall_seconds"] for r in requests if r.get("final") == "READY"]
    drift = [1000*(r["wall_t"]-r["t"]) for r in rows[:seconds]]
    valid = (result["ingress"]["dropped"] == 0 and result["ingress"]["code"] == 0
             and len(requests) == result["ingress"]["submitted"] == expected
             and {r["index"] for r in requests} == set(range(expected))
             and all(r["start"] < end for r in requests))
    return dict(goodput=goodput, backlog_min=slope(window, "backlog")*60, queue_min=slope(window, "waiting")*60,
                q_start=np.mean([r["waiting"] for r in window[:EDGE_WINDOW]]),
                q_end=np.mean([r["waiting"] for r in window[-EDGE_WINDOW:]]),
                recovery=wait, recovered=extra, recovery_rps=extra/wait if wait else 0.,
                generator_ok=valid, launch_ms=percentile(launch), dropped=result["ingress"]["dropped"],
                wall_launch_ms=percentile(wall_launch), wall_latency=percentile(wall_ready),
                wall_drift_ms=drift[-1]-drift[0])


def resource_metrics(rows):
    keys = ["db_cpu", "db_mib", "connections", "clients", "blocked", "active", "iowait", "gpu_percent",
            "gpu_mib", "k6_cpu", "k6_rss", "api_cpu", "api_rss", "waiting", "backlog", "swap"]
    keys += [k for i in range(1, 5) for k in (f"w{i}_cpu", f"w{i}_rss", f"w{i}_swap")]
    metrics = {key: describe(rows, key) for key in keys}
    for alias in ALIASES.values():
        if alias + "_cap" not in rows[0]:
            continue
        idle = sum(s[alias+"_idle"] for s in rows)
        queued = sum(s[alias+"_waiting"] > 0 for s in rows)
        metrics[alias] = dict(idle_s=idle, idle_pct=100*idle/len(rows), queued_s=queued,
                              busy=describe(rows, alias+"_busy"), waiting=describe(rows, alias+"_waiting"))
    for key in ("db_bytes", "queue_bytes", "archive_bytes", "public_bytes", "dead_tuples", "autovacuum"):
        metrics[key] = dict(begin=int(rows[0][key]), end=int(rows[-1][key]),
                            delta=int(rows[-1][key])-int(rows[0][key]))
    waits = Counter(w for s in rows for w in (s["waits"] or []))
    metrics["waits"] = dict(waits)
    metrics["min_mib"] = min(s["mib"] for s in rows)
    metrics["disk_free_mib"] = min(s["available_disk"] for s in rows)/MIB
    metrics["max_offset"] = max(abs(s["offset_s"]) for s in rows)
    return metrics


def distributions(requests, events):
    values = defaultdict(list)
    for r in requests:
        values["http_ms" if r["status"] == 202 else "http_failure_ms"].append(r["http_ms"])
        if "seconds" in r:
            values["total" if r["final"] == "READY" else "terminal_failure"].append(r["seconds"])
    for event in events:
        status = "" if event["status"] in ("SUCCEEDED", "ok") else "_failed"
        values[event["stage"]+status].append(event["elapsed"])
    return values


def metrics_for_run(folder):
    r, requests, timeline, events = export(folder)
    rate, duration = r["args"]["rate"], r["args"]["duration"]
    start = min(x["due"] for x in requests)
    ready = [v["t"] for v in r["terminal"].values() if v["status"] == "READY"]
    span = r.get("stopped", max(ready, default=r["sent_end"])) - start
    sample = distributions(requests, events)
    response_counts = Counter(x["status"] for x in requests)
    retry_fields = delivery_retry_metrics(r, folder=folder)
    stats = dict(n=len(requests), done=len(ready), elapsed=span, timeout=r["timeout"],
                 rps=len(ready)/span, warmup=r["warm"]["seconds"], status=dict(response_counts),
                 http_503=response_counts[503]/len(requests), cleanup=r["cleanup_seconds"],
                 offer_per_s=len(requests)/(duration if rate else max(x["end"] for x in requests)-start),
                 peaks=r["peaks"], deadlocks=r["deadlocks"], **retry_fields,
                 lost=r["lost"], duplicates=sum(r["duplicates"].values()), stuck=r["stuck"],
                 incomplete=r["incomplete"], orphan=r["orphan"], queue_residue=sum(r["queues"].values()),
                 latency={k: dict(n=len(v), **percentile(v)) for k, v in sample.items()})
    if rate:
        stats.update(rate_metrics(r, start, timeline, requests))
    main = timeline[STARTUP:duration] if rate else timeline
    stats["resources"] = resource_metrics(main)
    for stage in ALIASES:
        if stage in r["calls"]:
            stats.setdefault("stage_rate", {})[stage] = dict(
                arrivals=sum(row.get(ALIASES[stage]+"_started", 0) for row in main)/len(main),
                successes=sum(row.get(ALIASES[stage]+"_ok", 0) for row in main)/len(main),
                errors=sum(row.get(ALIASES[stage]+"_errors", 0) for row in main))
    (folder / "summary.json").write_text(json.dumps(stats, indent=2))
    return stats, sample, timeline


def compare_distributions(raw):
    tests = {}
    for key in sorted(raw["before"].keys() & raw["after"].keys()):
        before, after = raw["before"][key], raw["after"][key]
        result = mannwhitneyu(before, after, alternative="two-sided", method="asymptotic")
        tests[key] = dict(before=len(before), after=len(after), u=result.statistic, p=result.pvalue,
                          ratio=float(np.median(after)/np.median(before)) if np.median(before) > 0 else None,
                          before_quantiles=percentile(before), after_quantiles=percentile(after))
    return tests
