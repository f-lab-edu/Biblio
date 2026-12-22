"""Export aligned RED/USE data; keep the raw monotonic and wall-clock event streams."""
import csv
import json
from collections import Counter, defaultdict

import numpy as np

from .calibrate import read_lines
from .compare_clock import SampleClock
from .compare_worker import LIMITS

MIB = 1024 ** 2
STAGES = tuple(LIMITS)
ALIASES = dict(zip(STAGES, ("pre", "norm", "stt", "assembly", "vision", "embed"), strict=True))


def table(path, records):
    columns = list(dict.fromkeys(k for row in records for k in row))
    with path.open("w", newline="") as target:
        writer = csv.DictWriter(target, columns)
        writer.writeheader()
        writer.writerows(records)


def responses(folder, rate):
    return read_lines(folder / "k6-requests.log") if rate else read_lines(folder / "http.jsonl")[1:]


def stage_attempts(folder, timestamp):
    started = {}
    for event in read_lines(folder / "events.jsonl"):
        key = event["pid"], event["stage"], event["key"]
        if event["op"] in ("call", "start"):
            if key in started:
                raise ValueError(f"Overlapping starts for {key}")
            started[key] = event["t"]
        elif event["op"] in ("return", "end"):
            began = started.pop(key)
            yield dict(stage=event["stage"], key=event["key"], pid=event["pid"],
                       started=timestamp(began), t=timestamp(event["t"]), elapsed=event["t"]-began,
                       status=event.get("outcome", event.get("status", "ok")))
    for (pid, stage, key), began in started.items():
        yield dict(stage=stage, key=key, pid=pid, started=timestamp(began))


def aligned_readings(folder, tag, times, clock=None):
    raw = [row for row in read_lines(folder / (tag + ".jsonl")) if row["reading"] and
           (tag != "docker" or isinstance(row["reading"], dict))]
    if not raw:
        raise ValueError(f"No {tag} samples")
    if clock is not None and all("mono" in row for row in raw):
        stamps = np.array([clock.as_elapsed_time(row["mono"]) for row in raw])
    elif clock is not None and clock.wall_monotonic:
        stamps = np.array([clock.relative_time(row["t"]) for row in raw])
    else:
        stamps = np.array([row["t"] for row in raw])
    for t in times:
        idx = np.argmin(abs(stamps-t))
        yield raw[idx]["reading"], round(stamps[idx]-t, 4)


def docker_fields(reading):
    size = reading["MemUsage"].split()[0]
    unit = next(u for u in ("MiB", "GiB", "KiB", "B") if size.endswith(u))
    mib = float(size[:-len(unit)]) * {"MiB": 1, "GiB": 1024, "KiB": 1/1024, "B": 1/MIB}[unit]
    return dict(db_cpu=float(reading["CPUPerc"].strip("%")), db_mib=mib, db_io=reading["BlockIO"])


def process_fields(raw):
    fields = {}
    for name, sample in raw["procs"].items():
        fields.update({f"{name}_{k}": v for k, v in sample.items()})
    return fields


def stage_fields(raw):
    fields = {}
    for stage, counter in raw["stages"].items():
        name = ALIASES[stage]
        fields.update({f"{name}_{k}": v for k, v in counter.items()})
        fields[name + "_cap"] = LIMITS[stage]
        fields[name + "_idle"] = int(counter["waiting"] > 0 and counter["busy"] < LIMITS[stage])
    return fields


def base_fields(raw, start):
    row = {key: value for key, value in raw.items() if key not in ("stages", "procs")}
    row.update(elapsed=raw["t"]-start, waiting=sum(x["waiting"] for x in raw["stages"].values()),
               backlog=raw["registered"] - raw["ready"] - raw["failed"])
    row.update(process_fields(raw))
    row.update(stage_fields(raw))
    return row


def counters(requests, terminal, events, start):
    def bucket(t):
        return int(np.floor(t-start))

    counts = defaultdict(Counter)
    for request in requests:
        counts[bucket(request["due"])]["offered"] += 1
        counts[bucket(request["start"])]["sent"] += 1
        status = request["status"]
        code = "accepted" if status == 202 else ("refused" if status == 503 else "http_errors")
        counts[bucket(request["end"])][code] += 1
    for event in terminal.values():
        counts[bucket(event["t"])]["completed" if event["status"] == "READY" else "errors"] += 1
    for event in events:
        stage = event["stage"]
        name = ALIASES.get(stage, stage + "_call")
        counts[bucket(event["started"])][name + "_started"] += 1
        if "t" not in event:
            continue
        key = name + ("_ok" if event["status"] in ("ok", "SUCCEEDED") else "_errors")
        counts[bucket(event["t"])][key] += 1
    return counts


def aligned(folder, start, stop, requests, result, events, *, samples=None, clock=None):
    if samples is None:
        samples = read_lines(folder / "samples.jsonl")
    if clock is not None:
        for sample in samples:
            sample["wall_t"] = sample["t"]
            sample["t"] = clock.as_elapsed_time(sample["mono"])
    stamps = np.array([s["t"] for s in samples])
    counts = counters(requests, result["terminal"], events, start)
    times = start + np.arange(int(np.ceil(stop-start)))
    docker = list(aligned_readings(folder, "docker", times, clock))
    gpu = list(aligned_readings(folder, "gpu", times, clock)) if (folder / "gpu.jsonl").exists() else []
    for i, t in enumerate(times):
        sample = samples[int(np.argmin(abs(stamps-t)))]
        row = base_fields(sample, start)
        row.update(second=i, offset_s=sample["t"]-t, docker_offset_s=docker[i][1], **docker_fields(docker[i][0]))
        if gpu:
            _, util, mem, _ = gpu[i][0].split(",")
            row.update(gpu_percent=int(util), gpu_mib=int(mem))
        row.update({key: counts[i][key] for key in
                    ("offered", "sent", "accepted", "completed", "refused", "http_errors", "errors")})
        row.update(counts[i])
        yield row


def load_ingress_clock(folder):
    path = folder / "ingress-clock.jsonl"
    if not path.is_file():
        return None
    return {row["trace"]: row for row in read_lines(path)}


def has_monotonic_traffic(result, requests, *, rate, ingress):
    if not requests:
        return False
    terminals_have_mono = all("mono" in event for event in result["terminal"].values())
    if not terminals_have_mono:
        return False
    if rate:
        return ingress is not None and all(req.get("trace") in ingress for req in requests)
    return all("monotonic_start" in req and "monotonic_end" in req for req in requests)


def _anchor_hints(result, requests, *, rate, ingress, monotonic_traffic):
    if not monotonic_traffic:
        return None, None
    if "start" in result and "mono" in result:
        return result["start"] - result["mono"], None
    if rate:
        return None, min(ingress[req["trace"]]["start"] for req in requests)
    first = min(requests, key=lambda req: req["monotonic_start"])
    return first["due"] - first["monotonic_start"], None


def export(folder):
    result = json.loads((folder / "result.json").read_text())
    args = result["args"]
    rate = bool(args["rate"])
    requests = responses(folder, args["rate"])
    start = min(x["due"] for x in requests)
    samples = read_lines(folder / "samples.jsonl")
    ingress = load_ingress_clock(folder) if rate else None
    monotonic_traffic = has_monotonic_traffic(result, requests, rate=rate, ingress=ingress)
    anchor_offset, anchor_mono = _anchor_hints(
        result, requests, rate=rate, ingress=ingress, monotonic_traffic=monotonic_traffic,
    )
    clock = SampleClock(
        samples,
        start,
        allow_wall_rollback=monotonic_traffic,
        anchor_offset=anchor_offset,
        anchor_mono=anchor_mono,
    )
    if rate or monotonic_traffic:
        clock.align_traffic(result, requests, ingress=ingress, preserve_due=rate)
        start = min(x["due"] for x in requests)
        events = list(stage_attempts(folder, clock.as_elapsed_time))
        timeline_clock = clock
    else:
        events = list(stage_attempts(folder, clock.as_wall_time))
        timeline_clock = None
    stop = result.get("drained") or result["stopped"]
    timeline = list(aligned(folder, start, stop, requests, result, events,
                            samples=samples, clock=timeline_clock))
    table(folder / "timeline.csv", timeline)
    events = [event for event in events if "t" in event]
    table(folder / "durations.csv", events)
    for req in requests:
        req["http_ms"] = (req["end"]-req["due"])*1000
        outcome = result["terminal"].get(req["video"])
        if outcome:
            req["final"] = outcome["status"]
            req["seconds"] = outcome["t"] - req["due"]
    table(folder / "videos.csv", requests)
    return result, requests, timeline, events
