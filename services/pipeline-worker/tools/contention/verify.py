"""개별 실행의 DB 결과, 저장소, 호출 원본을 맞춰 보고 전후 중앙값을 비교한다."""

import json
from collections import Counter
from statistics import median

from .replay import ART, checked, load_sources, require_offline
from .run import IDENTITIES, count_deadlocks


def read(folder, name):
    return json.loads(checked(folder / f"{name}.json").read_text())


def verify_saved(folder, sources, *, permanent=False):
    mapping = read(folder, "videos")
    summary = read(folder, "summary")
    summary["deadlocks"] = count_deadlocks(folder)
    videos = read(folder, "final")
    assert set(mapping.values()) == set(sources)
    assert len(videos) == len(mapping) == 26
    assert summary["finished"] and not summary["running"]
    assert summary["duplicates"] == dict.fromkeys(IDENTITIES, 0)
    counts = summary["rows"]
    assert counts["pipeline_run"] == 26 and counts["pipeline_audio_part"] == 128
    chunks = 0
    for video in videos:
        video_id = video["id"]
        if permanent and video_id == next(iter(mapping)):
            assert video["status"] == "FAILED" and video["failure_code"]
            assert video["failed_stage"] == "TRANSCRIBE_PART"
            continue
        assert video["status"] == "READY" and video["assembly_completed"]
        count = sources[mapping[video_id]]["part_count"]
        assert count == video["parts"] == video["next_part_index"] == video["total_part_count"]
        chunks += video["next_chunk_index"]
    assert chunks == counts["chunk"] == counts["pipeline_chunk_work"]
    assert chunks == counts["vector_index_entry"] == counts["asset"]
    objects = checked(folder / "objects")
    results = list(objects.rglob("transcription-parts/*.json"))
    assert len(results) == sum(v["parts"] for v in videos)
    assert len({(p.parents[3].name, p.name) for p in results}) == len(results)
    expected_runs = {v["id"]: v["run_id"] for v in videos}
    for path in results:
        result = json.loads(checked(path).read_text())
        assert result["pipeline_run_id"] == expected_runs[path.parents[3].name]
        assert path.name == f"part-{result['part_index']:03d}.json"
    assert len(list(objects.rglob("*.jpg"))) == counts["pipeline_frame_candidate"] + chunks
    return summary


def group(label, size, sources, *, permanent=False):
    rows = []
    for i in range(1, size + 1):
        folder = checked(ART / "runs" / label / f"{i:02d}")
        row = verify_saved(folder, sources, permanent=permanent)
        if row["scenario"] in {"random", "last"}:
            assert row["calls"]["worker"] == 2
            assert any(v["status"] == "PROCESSING" for v in read(folder, "killed"))
        rows.append(row)
    return rows


def totals(rows):
    counts, repeats = Counter(), Counter()
    for row in rows:
        counts.update(row["calls"])
        repeats.update(row["repeated_calls"])
    return dict(
        seconds=[r["seconds"] for r in rows],
        deadlocks=[r["deadlocks"] for r in rows],
        calls=dict(counts), repeated_calls=dict(repeats),
    )


def main():
    require_offline()
    sources = load_sources()
    before = group("before-normal", 5, sources)
    after = group("verified-normal", 5, sources)
    crashes = group("after-last", 1, sources) + group("after-random", 9, sources)
    invalid = group("after-permanent", 1, sources, permanent=True)
    assert all(not r["deadlocks"] for r in after + crashes + invalid)
    assert invalid[0]["repeated_calls"]["stt"] == 0
    assert crashes[0]["calls"]["kill_after_commit"] == 1
    assert all(row["rows"] == before[0]["rows"] for row in before + after + crashes)
    medians = [median(26 * 60 / r["seconds"] for r in rows) for rows in (before, after)]
    change = 100 * (medians[1] / medians[0] - 1)
    assert change >= -5
    print(json.dumps(dict(
        videos_per_minute=medians, change_percent=change,
        rows=before[0]["rows"], before=totals(before), after=totals(after),
        crashes=totals(crashes), permanent=totals(invalid),
    ), indent=2))


if __name__ == "__main__":
    main()
