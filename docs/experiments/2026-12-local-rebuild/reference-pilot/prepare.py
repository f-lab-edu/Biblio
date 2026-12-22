import hashlib
import itertools
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from pilot_paths import BASE, artifact_path, component

DUMP = BASE / "backup/app-20261211.dump"
QUESTIONS = Path(__file__).resolve().parents[1] / "eval-set/questions.json"
IDS = [
    "004",
    "014",
    "022",
    "024",
    "031",
    "044",
    "048",
    "053",
    "055",
    "060",
    "061",
    "073",
    "088",
    "090",
    "103",
    "110",
    "111",
    "119",
    "121",
    "135",
    "153",
    "157",
    "163",
    "175",
    "186",
    "192",
    "195",
    "201",
    "202",
    "204",
]


def require(condition, label):
    if not condition:
        raise ValueError(label)


def save(path, record):
    with path.open("x", encoding="utf8") as file:
        json.dump(record, file, ensure_ascii=False, indent=2)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def read_tables():
    args = ["pg_restore", "-a", "-f", "-"]
    for table in ("video", "pipeline_run", "pipeline_audio_part", "transcript_segment"):
        args.extend(["-t", table])
    lines = iter(subprocess.check_output([*args, DUMP], text=True).split("\n"))
    tables = defaultdict(list)
    for line in lines:
        if line.startswith("COPY public."):
            name = line.split()[1].split(".")[1]
            columns = line.split("(")[1].split(")")[0].split(", ")
            for row in lines:
                if row == "\\.":
                    break
                tables[name].append(dict(zip(columns, row.split("\t"), strict=True)))
    return tables


def check_parts(tables, runs):
    parts = {
        p["audio_part_id"]: p
        for p in tables["pipeline_audio_part"]
        if p["pipeline_run_id"] in runs
    }
    hashes = {}
    files = list((BASE / "backup/stt-results").rglob("*.json"))
    for path in files:
        raw = json.loads(path.read_text())
        if raw["pipeline_run_id"] not in runs:
            continue
        key = raw["audio_part_id"]
        require(key not in hashes and raw["words"], key)
        for field in ("pipeline_run_id", "part_index", "start_ms", "end_ms"):
            require(str(raw[field]) == parts[key][field], (key, field))
        hashes[key] = digest(path)
    require(
        len(files) == 243 and len(parts) == 128 and parts.keys() == hashes.keys(),
        "parts",
    )
    for run, count in runs.items():
        sequence = sorted(
            (p for p in parts.values() if p["pipeline_run_id"] == run),
            key=lambda p: int(p["part_index"]),
        )
        require(len(sequence) == count > 0, run)
        for left, right in itertools.pairwise(sequence):
            require(int(left["end_ms"]) - int(right["start_ms"]) == 5000, run)
    return hashes


def sources(tables, registration):
    videos = {
        v["id"]: v
        for v in tables["video"]
        if v["project_id"] == registration["project_id"] and v["status"] == "READY"
    }
    ready = {
        v["video_id"] for v in registration["videos"].values() if v["status"] == "READY"
    }
    require(len(ready) == 26 and ready == videos.keys(), "videos")
    runs = [r for r in tables["pipeline_run"] if r["video_id"] in ready]
    require(
        Counter(r["status"] for r in runs) == {"COMPLETED": 26, "FAILED": 3}, "runs"
    )
    completed = [r for r in runs if r["status"] == "COMPLETED"]
    hashes = check_parts(
        tables, {r["id"]: int(r["total_part_count"]) for r in completed}
    )
    by_video = {r["video_id"]: r["id"] for r in completed}
    require(by_video.keys() == ready, "ambiguous runs")
    segments = defaultdict(list)
    for row in tables["transcript_segment"]:
        if row["video_id"] in ready:
            text = row["text"]
            require(
                text.strip()
                and "\\" not in text.replace("\\\\", "")
                and row["stt_model_version"] == "chirp_3",
                row["id"],
            )
            segments[row["video_id"]].append(
                [int(row[k]) for k in ("segment_index", "start_ms", "end_ms")]
                + [text.replace("\\\\", "\\")]
            )
    require(sum(map(len, segments.values())) == 6301, "segments")
    for key, video in videos.items():
        rows = sorted(segments[key])
        require(video["status"] == "READY" and rows, key)
        last = -1
        for index, (number, start, end, _) in enumerate(rows):
            require(number == index and last <= start < end, (key, number, start, end))
            last = start
        videos[key] = {"title": video["title"], "run": by_video[key], "rows": rows}
    return videos, hashes


def packet(question, videos, mapping):
    blocks = []
    for answer in question["answers"]:
        key = answer["video_id"]
        require(mapping[answer["v"]]["video_id"] == key, key)
        rows = videos[key]["rows"]
        hits = [
            i
            for i, start, end, _ in rows
            if start < answer["end_ms"] and end > answer["start_ms"]
        ]
        require(hits and answer["start_ms"] < answer["end_ms"], answer)
        blocks.append({**answer, **videos[key], "hits": hits})
    return {"qid": question["qid"], "query": question["query"], "videos": blocks}


def prepare(root):
    started = datetime.now(UTC).isoformat()
    registration = BASE / "registration.json"
    hashes = {p.name: digest(p) for p in (QUESTIONS, DUMP, registration)}
    require(
        hashes[QUESTIONS.name]
        == digest(BASE / "questions-final/questions.json")
        == "def8b61679e2ccbb09e7d216c2a633ec3237c0f6c85c8a516d0ee822de66baae",
        "questions",
    )
    require(
        hashes[DUMP.name]
        == "d519912c9276c528e883be7282ba379942034d88e3d03d496df6f5ba350e86a0",
        "dump",
    )
    registry = json.loads(registration.read_text())
    videos, parts = sources(read_tables(), registry)
    selected = [q for q in json.loads(QUESTIONS.read_text()) if q["qid"][1:] in IDS]
    require([q["qid"] for q in selected] == ["q" + i for i in IDS], "sample")
    require([q["qid"] for q in selected if q.get("stt_error")] == ["q031"], "stt")
    require(
        [q["qid"] for q in selected if q["type"] == "no_answer"]
        == ["q" + i for i in IDS[-5:]],
        "refusal",
    )
    inputs = [packet(q, videos, registry["videos"]) for q in selected]
    require(len({b["v"] for p in inputs for b in p["videos"]}) == 18, "scope")
    root.mkdir(parents=True)
    for name in ("inputs", "generated", "worker-a", "worker-b", "adjudication"):
        (root / name).mkdir()
    checksums = {}
    for item in inputs:
        qid = item["qid"]
        expected = 2 if qid in ("q022", "q111") else 1
        if qid[1:] in IDS[-5:]:
            expected = 0
        require(len(item["videos"]) == expected, qid)
        path = root / "inputs" / (qid + ".json")
        save(path, item)
        checksums[qid] = digest(path)
    save(
        root / "manifest.json",
        {
            "started": started,
            "sources": hashes,
            "parts": parts,
            "inputs": checksums,
            "git": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
        },
    )


if __name__ == "__main__":
    prepare(artifact_path(BASE / "reference-pilot" / component(sys.argv[1])))
