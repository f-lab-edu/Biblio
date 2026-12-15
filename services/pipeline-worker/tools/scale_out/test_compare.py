"""Offline checks for the optional bench group. No API, database or credentials are needed."""
import json
from collections import defaultdict

import pytest

from tools.scale_out import compare_plot
from tools.scale_out.compare_clock import SampleClock
from tools.scale_out.compare_series import counters, stage_attempts, stage_fields
from tools.scale_out.compare_stats import distributions, exclusion_suffix, rate_metrics


def test_clock_retains_a_late_send_in_the_scheduled_latency():
    samples = [{"t": 1000 + i * 1.003, "mono": 100 + i} for i in range(181)]
    clock = SampleClock(samples, 1000)
    request = {"video": "one", "due": 1100, "start": 1101.303, "end": 1102.306}
    result = {"terminal": {"one": {"t": 1120.36}}, "drained": 1180.54}

    clock.align_traffic(result, [request])

    assert request["start"] - request["due"] == pytest.approx(1)
    assert request["end"] - request["due"] == pytest.approx(2)
    assert request["wall_seconds"] == pytest.approx(20.36)
    assert result["terminal"]["one"]["t"] - request["due"] == pytest.approx(20)
    assert result["drained"] == pytest.approx(1180)
    assert clock.as_wall_time(140) == pytest.approx(1040.12)


@pytest.mark.parametrize("field", ["t", "mono"])
def test_clock_rejects_repeated_timestamps(field):
    samples = [{"t": 1, "mono": 1}, {"t": 2, "mono": 2}]
    samples[1][field] = 1
    with pytest.raises(ValueError, match="Non-increasing"):
        SampleClock(samples, 1)


@pytest.fixture
def constant_arrivals():
    terminal = {i: {"t": t, "status": "READY"} for i, t in enumerate([29, 30, 180])}
    result = {
        "args": {"duration": 180, "count": 3},
        "ingress": {"code": 0, "submitted": 3, "dropped": 0},
        "terminal": terminal,
        "drained": 184,
    }
    rows = [{"second": i, "t": i, "wall_t": i, "waiting": i, "backlog": 1} for i in range(185)]
    requests = [{"index": i, "due": t, "start": t + .1, "wall_start": t + .1}
                for i, t in enumerate([0, 60, 120])]
    return result, rows, requests


def test_goodput_excludes_startup_and_counts_the_last_deadline_in_recovery(constant_arrivals):
    result, rows, requests = constant_arrivals
    report = rate_metrics(result, 0, rows, requests)
    assert report["generator_ok"]
    assert report["goodput"] == pytest.approx(1 / 150)
    assert report["recovered"] == 1
    assert report["recovery"] == pytest.approx(4)
    assert report["queue_min"] == pytest.approx(60)
    assert report["launch_ms"]["p99"] == pytest.approx(100)


@pytest.mark.parametrize("field,value", [("dropped", 1), ("code", 99), ("submitted", 2)])
def test_failed_load_generator_is_excluded(constant_arrivals, field, value):
    result, rows, requests = constant_arrivals
    result["ingress"][field] = value
    report = rate_metrics(result, 0, rows, requests)
    assert exclusion_suffix({"timeout": False, **report}) == "_invalid_load"


def test_reject_missing_duplicate_or_out_of_window_sends(constant_arrivals):
    result, rows, requests = constant_arrivals
    for batch in (requests[:2], requests[:2] + requests[:1], requests[:2] + [dict(requests[2], start=180)]):
        assert not rate_metrics(result, 0, rows, batch)["generator_ok"]
    assert exclusion_suffix({"timeout": True}) == "_partial"


def test_rejections_and_processing_failures_have_separate_latency_samples():
    requests = [
        {"status": 503, "due": 0, "start": .1, "end": .2, "http_ms": 200},
        {"status": 202, "due": 1, "start": 2, "end": 3, "http_ms": 2000, "final": "FAILED", "seconds": 4},
    ]
    counts = counters(requests, {"one": {"t": 5, "status": "FAILED"}}, [], 0)
    assert counts[0]["refused"] == counts[1]["offered"] == counts[2]["sent"] == 1
    assert counts[3]["accepted"] == counts[5]["errors"] == 1
    assert counts[5]["completed"] == 0
    samples = distributions(requests, [])
    assert samples["http_failure_ms"] == [200]
    assert samples["terminal_failure"] == [4]
    assert "total" not in samples


def test_missing_end_of_killed_work_is_not_paired_with_the_new_worker(tmp_path):
    events = [{"pid": pid, "stage": "stt", "key": "one", "op": op, "t": t}
              for pid, op, t in [(1, "call", 0), (2, "call", 10), (2, "return", 12)]]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
    event, interrupted = stage_attempts(tmp_path, lambda t: 100 + t)
    assert event["pid"] == 2
    assert event["elapsed"] == pytest.approx(2)
    counts = counters([], {}, [event, interrupted], 100)
    assert counts[0]["stt_call_started"] == counts[10]["stt_call_started"] == 1
    assert counts[12]["stt_call_ok"] == 1
    assert "t" not in interrupted


def test_idle_time_requires_free_capacity_and_waiting_in_the_same_stage():
    fields = stage_fields({"stages": {
        "TRANSCRIBE_PART": {"waiting": 15, "busy": 4},
        "ENRICH_CHUNK": {"waiting": 1, "busy": 1},
        "EMBED_BATCH": {"waiting": 0, "busy": 0},
    }})
    assert fields["stt_idle"] == fields["embed_idle"] == 0
    assert fields["vision_idle"] == 1
    assert "assembly_cap" not in fields


def test_only_complete_pairs_enter_the_distribution_test(tmp_path):
    raw = {side: defaultdict(list) for side in compare_plot.SIDES}
    compare_plot.add_pair(raw, {"before": {"total": [600]}})
    compare_plot.add_pair(raw, {"before": {"total": [3]}, "after": {"total": [2]}})
    assert raw["before"]["total"] == [3]
    assert raw["after"]["total"] == [2]
    (tmp_path / "partial.json").write_text('{"reason": "memory"}')
    (tmp_path / "timeline.csv").write_text("second,waiting\n0,5\n")
    metrics, samples, ticks = compare_plot.trial_for_plot(tmp_path)
    assert metrics is None and not samples
    assert ticks == [{"second": "0", "waiting": "5"}]
