"""Offline checks for the optional bench group. No API, database or credentials are needed."""
import asyncio
import json
from collections import defaultdict
from uuid import uuid4

import pytest

from tools.scale_out import burst, compare, compare_plot, compare_report
from tools.scale_out.compare_clock import SampleClock
from tools.scale_out.compare_series import counters, stage_attempts, stage_fields
from tools.scale_out.compare_stats import (
    delivery_retry_metrics,
    distributions,
    exclusion_suffix,
    rate_metrics,
)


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


def _write_events(folder, events):
    (folder / "events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )


class _FakeCompareDb:
    def __init__(
        self,
        *,
        existing_tables: set[str],
        redelivery_totals: dict[str, int] | None = None,
        published_row: dict[str, int | None] | None = None,
        handoff_rows: list[dict[str, object]] | None = None,
    ) -> None:
        self._existing_tables = set(existing_tables)
        self._redelivery_totals = dict(redelivery_totals or {})
        self._published_row = published_row or {
            "normalize": 0,
            "stt": 0,
            "vision": 0,
            "embed": 0,
        }
        self._handoff_rows = list(handoff_rows or [])
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    async def fetchrow(self, query: str, *args: object):
        await asyncio.sleep(0)
        self.queries.append((query, args))
        return dict(self._published_row)

    async def fetchval(self, query: str, *args: object):
        await asyncio.sleep(0)
        self.queries.append((query, args))
        if "to_regclass('pipeline_message_handoff')" in query:
            return "pipeline_message_handoff" in self._existing_tables
        if "to_regclass($1)" in query:
            return args[0] in self._existing_tables
        for queue, total in self._redelivery_totals.items():
            if f"pgmq.q_{queue.lower()}" in query or f"pgmq.a_{queue.lower()}" in query:
                return total
        return 0

    async def fetch(self, query: str, *args: object):
        await asyncio.sleep(0)
        self.queries.append((query, args))
        return list(self._handoff_rows)


class TestCompareRetryAndHandoffBreakdown:
    @pytest.mark.asyncio
    async def test_published_retries_and_same_receipt_redeliveries_are_counted_separately(
        self,
    ) -> None:
        warm_id = uuid4()
        tables = {
            f"pgmq.{prefix}_{queue.lower()}"
            for queue in compare.REDELIVERY_QUEUES
            for prefix in ("q", "a")
        } | {"pipeline_message_handoff"}
        db = _FakeCompareDb(
            existing_tables=tables,
            published_row={"normalize": None, "stt": 1, "vision": 0, "embed": 2},
            redelivery_totals={"TRANSCRIBE_PART": 3, "ENRICH_CHUNK": 1},
            handoff_rows=[{"queue_name": "TRANSCRIBE_PART", "total": 2}],
        )

        published = await compare.published_retries(db, exclude_video=warm_id)
        redeliveries = await compare.same_receipt_redeliveries(db, exclude_video=str(warm_id))
        pending_handoffs = await compare.active_db_handoffs(db)

        assert published == {"normalize": 0, "stt": 1, "vision": 0, "embed": 2}
        assert redeliveries == {
            "PREPROCESS_REQUEST": 0,
            "NORMALIZE_VIDEO": 0,
            "TRANSCRIBE_PART": 3,
            "ASSEMBLE_CHUNKS": 0,
            "ENRICH_CHUNK": 1,
            "EMBED_BATCH": 0,
        }
        assert pending_handoffs == {"TRANSCRIBE_PART": 2}
        assert any("read_ct - 1" in query for query, _ in db.queries)
        assert any(args == (str(warm_id),) for _, args in db.queries)

    @pytest.mark.asyncio
    async def test_legacy_before_schema_handles_missing_assemble_and_handoff_tables(
        self,
    ) -> None:
        legacy_queues = (
            "PREPROCESS_REQUEST",
            "NORMALIZE_VIDEO",
            "TRANSCRIBE_PART",
            "ENRICH_CHUNK",
            "EMBED_BATCH",
        )
        tables = {
            f"pgmq.{prefix}_{queue.lower()}"
            for queue in legacy_queues
            for prefix in ("q", "a")
        }
        db = _FakeCompareDb(
            existing_tables=tables,
            redelivery_totals={"TRANSCRIBE_PART": 2},
        )

        redeliveries = await compare.same_receipt_redeliveries(db)
        pending_handoffs = await compare.active_db_handoffs(db)

        assert redeliveries["ASSEMBLE_CHUNKS"] == 0
        assert redeliveries["TRANSCRIBE_PART"] == 2
        assert pending_handoffs == {}
        assert compare.BEFORE_SCHEMA == "0016_pipeline_failed_stages"
        assert {
            "0019_pipeline_references",
            "0020_pipeline_message_handoff",
            "0021_stt_operation_checkpoint",
        } <= compare.AFTER_SCHEMAS

    def test_analyze_distinguishes_business_retry_from_crash_and_skip_handoffs(
        self,
        tmp_path,
    ) -> None:
        events = [
            # 1) Business retry via set_vt (read_ct 1 -> 2, handoff_count stays 0): NOT a handoff.
            {"t": 1.0, "op": "start", "pid": 10, "stage": "ENRICH_CHUNK", "key": "m1", "read_ct": 1, "handoff_count": 0},
            {"t": 1.1, "op": "call", "pid": 10, "stage": "vision", "key": "chunk-1"},
            {"t": 1.2, "op": "return", "pid": 10, "stage": "vision", "key": "chunk-1"},
            {"t": 1.2, "op": "end", "pid": 10, "stage": "ENRICH_CHUNK", "key": "m1", "outcome": "exception"},
            {"t": 2.0, "op": "start", "pid": 20, "stage": "ENRICH_CHUNK", "key": "m1", "read_ct": 2, "handoff_count": 0},
            {"t": 2.1, "op": "call", "pid": 20, "stage": "vision", "key": "chunk-1"},
            {"t": 2.2, "op": "return", "pid": 20, "stage": "vision", "key": "chunk-1"},
            {"t": 2.3, "op": "end", "pid": 20, "stage": "ENRICH_CHUNK", "key": "m1", "outcome": "SUCCEEDED"},
            # 2) SIGKILL mid-STT on after 0020+ (read_ct stays 1, handoff_count 0 -> 1): handoff + repeated.
            {"t": 3.0, "op": "start", "pid": 10, "stage": "TRANSCRIBE_PART", "key": "m2", "read_ct": 1, "handoff_count": 0},
            {"t": 3.1, "op": "call", "pid": 10, "stage": "stt", "key": "v1/0"},
            {"t": 3.3, "op": "start", "pid": 20, "stage": "TRANSCRIBE_PART", "key": "m2", "read_ct": 1, "handoff_count": 1},
            {"t": 3.4, "op": "call", "pid": 20, "stage": "stt", "key": "v1/0"},
            {"t": 3.5, "op": "return", "pid": 20, "stage": "stt", "key": "v1/0"},
            {"t": 3.6, "op": "end", "pid": 20, "stage": "TRANSCRIBE_PART", "key": "m2", "outcome": "SUCCEEDED"},
            # 3) SIGKILL after DB commit before ack -> idempotent skip: handoff + skipped, repeated == 0.
            {"t": 4.0, "op": "start", "pid": 10, "stage": "NORMALIZE_VIDEO", "key": "m3", "read_ct": 1, "handoff_count": 0},
            {"t": 4.3, "op": "skip", "pid": 20, "stage": "NORMALIZE_VIDEO", "key": "m3", "reason": "already_completed", "read_ct": 1, "handoff_count": 1},
        ]
        _write_events(tmp_path, events)

        stats = burst.analyze(tmp_path, [])

        assert stats["repeated"]["ENRICH_CHUNK"] == 1
        assert stats["handoffs"]["ENRICH_CHUNK"] == 0
        assert stats["repeated"]["vision"] == 1
        assert stats["handoffs"]["vision"] == 0

        assert stats["repeated"]["TRANSCRIBE_PART"] == 1
        assert stats["handoffs"]["TRANSCRIBE_PART"] == 1
        assert stats["repeated"]["stt"] == 1
        assert stats["handoffs"]["stt"] == 1

        assert stats["skipped"]["NORMALIZE_VIDEO"] == 1
        assert stats["handoffs"]["NORMALIZE_VIDEO"] == 1
        assert stats["repeated"]["NORMALIZE_VIDEO"] == 0

    def test_analyze_detects_legacy_kill_and_term_handoffs_without_handoff_count_column(
        self,
        tmp_path,
    ) -> None:
        events = [
            # Legacy SIGKILL (no handoff_count field, no end event)
            {"t": 10.0, "op": "start", "pid": 100, "stage": "TRANSCRIBE_PART", "key": "7"},
            {"t": 10.1, "op": "call", "pid": 100, "stage": "stt", "key": "vid/0"},
            {"t": 22.0, "op": "start", "pid": 200, "stage": "TRANSCRIBE_PART", "key": "7"},
            {"t": 22.1, "op": "call", "pid": 200, "stage": "stt", "key": "vid/0"},
            {"t": 22.2, "op": "return", "pid": 200, "stage": "stt", "key": "vid/0"},
            {"t": 22.3, "op": "end", "pid": 200, "stage": "TRANSCRIBE_PART", "key": "7", "outcome": "SUCCEEDED"},
            # Legacy SIGTERM cancellation (end outcome=exception right after kill sent)
            {"t": 30.0, "op": "start", "pid": 300, "stage": "ENRICH_CHUNK", "key": "8"},
            {"t": 30.05, "op": "end", "pid": 300, "stage": "ENRICH_CHUNK", "key": "8", "outcome": "exception"},
            {"t": 30.10, "op": "start", "pid": 400, "stage": "ENRICH_CHUNK", "key": "8"},
            {"t": 30.20, "op": "end", "pid": 400, "stage": "ENRICH_CHUNK", "key": "8", "outcome": "SUCCEEDED"},
        ]
        _write_events(tmp_path, events)
        kills = [
            {"pid": 100, "key": "7", "stage": "TRANSCRIBE_PART", "sent": 10.2, "exit": 10.3},
            {"pid": 300, "key": "8", "stage": "ENRICH_CHUNK", "sent": 30.02, "exit": 30.15},
        ]

        stats = burst.analyze(tmp_path, kills)

        assert stats["handoffs"]["TRANSCRIBE_PART"] == 1
        assert stats["handoffs"]["stt"] == 1
        assert stats["handoffs"]["ENRICH_CHUNK"] == 1
        assert stats["repeated"]["TRANSCRIBE_PART"] == 1
        assert stats["repeated"]["ENRICH_CHUNK"] == 1

    def test_analyze_detects_graceful_cancelled_handoff_without_read_ct_increment(
        self,
        tmp_path,
    ) -> None:
        events = [
            {"t": 1.0, "op": "start", "pid": 10, "stage": "ENRICH_CHUNK", "key": "m9", "read_ct": 1, "handoff_count": 0},
            {"t": 1.1, "op": "end", "pid": 10, "stage": "ENRICH_CHUNK", "key": "m9", "outcome": "cancelled"},
            {"t": 1.2, "op": "start", "pid": 20, "stage": "ENRICH_CHUNK", "key": "m9", "read_ct": 1, "handoff_count": 0},
            {"t": 1.3, "op": "end", "pid": 20, "stage": "ENRICH_CHUNK", "key": "m9", "outcome": "SUCCEEDED"},
        ]
        _write_events(tmp_path, events)

        stats = burst.analyze(tmp_path, [])

        assert stats["handoffs"]["ENRICH_CHUNK"] == 1
        assert stats["repeated"]["ENRICH_CHUNK"] == 1

    def test_delivery_retry_metrics_keeps_new_and_legacy_records_clear_without_double_counting(
        self,
        tmp_path,
    ) -> None:
        new_result = {
            "attempts": {"normalize": 0, "stt": 1, "vision": 0, "embed": 0},
            "published_attempts": {"normalize": 0, "stt": 1, "vision": 0, "embed": 0},
            "redeliveries": {
                "PREPROCESS_REQUEST": 0,
                "NORMALIZE_VIDEO": 0,
                "TRANSCRIBE_PART": 2,
                "ASSEMBLE_CHUNKS": 0,
                "ENRICH_CHUNK": 1,
                "EMBED_BATCH": 0,
            },
            "handoffs": {
                "TRANSCRIBE_PART": 1,
                "stt": 1,
                "ENRICH_CHUNK": 0,
                "vision": 0,
            },
            "pending_handoffs": {"TRANSCRIBE_PART": 0},
            "repeated": {
                "TRANSCRIBE_PART": 3,
                "stt": 4,
                "ENRICH_CHUNK": 1,
                "vision": 1,
            },
        }

        breakdown = delivery_retry_metrics(new_result)

        assert breakdown["attempts"] == {"normalize": 0, "stt": 1, "vision": 0, "embed": 0}
        assert breakdown["published_attempts"] == {"normalize": 0, "stt": 1, "vision": 0, "embed": 0}
        assert breakdown["redeliveries"]["TRANSCRIBE_PART"] == 2
        assert breakdown["retry_summary"] == {
            "published_attempts_total": 1,
            "same_receipt_redeliveries_total": 3,
            "delivery_retries_total": 4,
            "interrupted_handoffs_total": 1,
            "pending_handoffs_total": 0,
            "repeated_stage_calls_total": 4,
            "repeated_adapter_calls_total": 5,
        }

        # Existing legacy record (no redeliveries / published_attempts / handoffs keys in result.json).
        _write_events(
            tmp_path,
            [
                {"t": 1.0, "op": "start", "pid": 1, "stage": "TRANSCRIBE_PART", "key": "99"},
                {"t": 1.1, "op": "call", "pid": 1, "stage": "stt", "key": "v/0"},
                {"t": 2.0, "op": "start", "pid": 2, "stage": "TRANSCRIBE_PART", "key": "99"},
                {"t": 2.1, "op": "call", "pid": 2, "stage": "stt", "key": "v/0"},
                {"t": 2.2, "op": "return", "pid": 2, "stage": "stt", "key": "v/0"},
                {"t": 2.3, "op": "end", "pid": 2, "stage": "TRANSCRIBE_PART", "key": "99", "outcome": "SUCCEEDED"},
            ],
        )
        legacy_result = {
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {"TRANSCRIBE_PART": 1, "stt": 1},
            "kills": [{"pid": 1, "key": "99", "stage": "TRANSCRIBE_PART", "sent": 1.2, "exit": 1.3}],
        }

        legacy_breakdown = delivery_retry_metrics(legacy_result, folder=tmp_path)

        assert legacy_breakdown["redeliveries"] is None
        assert "same_receipt_redeliveries_total" not in legacy_breakdown["retry_summary"]
        assert "delivery_retries_total" not in legacy_breakdown["retry_summary"]
        assert legacy_breakdown["handoffs"] == {"TRANSCRIBE_PART": 1, "stt": 1}
        assert legacy_breakdown["retry_summary"]["interrupted_handoffs_total"] == 1
        assert legacy_breakdown["retry_summary"]["repeated_stage_calls_total"] == 1
        assert legacy_breakdown["retry_summary"]["repeated_adapter_calls_total"] == 1
        assert "resume_ms" not in legacy_result["kills"][0]

    def test_compare_report_trial_supports_legacy_summary_without_modifying_files(
        self,
        tmp_path,
    ) -> None:
        _write_events(
            tmp_path,
            [
                {"t": 1.0, "op": "start", "pid": 1, "stage": "TRANSCRIBE_PART", "key": "50"},
                {"t": 2.0, "op": "start", "pid": 2, "stage": "TRANSCRIBE_PART", "key": "50"},
                {"t": 2.2, "op": "end", "pid": 2, "stage": "TRANSCRIBE_PART", "key": "50", "outcome": "SUCCEEDED"},
            ],
        )
        legacy_result = {
            "args": {"rate": 0, "duration": 180},
            "start": 100.0,
            "drained": 110.0,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {"TRANSCRIBE_PART": 1, "stt": 1},
            "kills": [{"pid": 1, "key": "50", "stage": "TRANSCRIBE_PART", "sent": 1.1, "exit": 1.2}],
        }
        legacy_summary = {
            "timeout": False,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeats": {"TRANSCRIBE_PART": 1, "stt": 1},
        }
        summary_text = json.dumps(legacy_summary)
        (tmp_path / "result.json").write_text(json.dumps(legacy_result))
        (tmp_path / "summary.json").write_text(summary_text)
        (tmp_path / "work.json").write_text("[]")
        (tmp_path / "timeline.csv").write_text(
            "second,blocked,docker_offset_s,db_bytes,queue_bytes,archive_bytes,public_bytes,"
            "dead_tuples,autovacuum,db_cpu,db_mib,waiting,backlog,connections,iowait,completed,offered\n"
            "0,0,0.01,100,10,10,80,0,0,1.0,50.0,0,0,5,0.0,1,1\n"
        )

        metrics, _minutes = compare_report.trial(tmp_path)

        assert metrics["retry_summary.published_attempts_total"] == pytest.approx(0.0)
        assert metrics["retry_summary.interrupted_handoffs_total"] == pytest.approx(1.0)
        assert metrics["retry_summary.repeated_stage_calls_total"] == pytest.approx(1.0)
        assert metrics["retry_summary.repeated_adapter_calls_total"] == pytest.approx(1.0)
        assert "retry_summary.same_receipt_redeliveries_total" not in metrics
        assert (tmp_path / "summary.json").read_text() == summary_text
