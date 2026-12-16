"""Offline checks for the optional bench group. No API, database or credentials are needed."""
import asyncio
import json
import os
import subprocess
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tools.scale_out import burst, compare, compare_plot, compare_report, compare_series, compare_stats
from tools.scale_out.compare_clock import SampleClock
from tools.scale_out.compare_series import counters, stage_attempts, stage_fields
from tools.scale_out.compare_stats import (
    delivery_retry_metrics,
    distributions,
    exclusion_suffix,
    rate_metrics,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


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


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _write_alembic_chain(root: Path, revisions: list[str]) -> Path:
    api_dir = root / "services" / "core-api"
    (api_dir / "src").mkdir(parents=True, exist_ok=True)
    versions_dir = api_dir / "alembic" / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)
    previous = None
    for revision in revisions:
        down = "None" if previous is None else repr(previous)
        (versions_dir / f"{revision}.py").write_text(
            f'revision = {revision!r}\ndown_revision = {down}\nbranch_labels = None\ndepends_on = None\n',
            encoding="utf-8",
        )
        previous = revision
    return api_dir


class _FakeSchemaDb:
    def __init__(self, versions: list[str]) -> None:
        self._versions = versions

    async def fetch(self, _query: str, *_args: object) -> list[dict[str, str]]:
        await asyncio.sleep(0)
        return [{"version_num": version} for version in self._versions]


def _make_sample_row(
    *,
    t: float,
    mono: float,
    registered: int,
    ready: int,
    legacy: bool = False,
) -> dict[str, object]:
    stages = {
        "PREPROCESS_REQUEST": {"busy": 0, "waiting": 0, "messages": 0, "archive": 0},
        "NORMALIZE_VIDEO": {"busy": 0, "waiting": 0, "messages": 0, "archive": 0},
        "TRANSCRIBE_PART": {"busy": 0, "waiting": 0, "messages": 0, "archive": 0},
        "ENRICH_CHUNK": {"busy": 0, "waiting": 0, "messages": 0, "archive": 0},
        "EMBED_BATCH": {"busy": 0, "waiting": 0, "messages": 0, "archive": 0},
    }
    if not legacy:
        stages["ASSEMBLE_CHUNKS"] = {"busy": 0, "waiting": 0, "messages": 0, "archive": 0}
    return {
        "t": t,
        "mono": mono,
        "registered": registered,
        "ready": ready,
        "failed": 0,
        "clients": 2,
        "connection_limit": 100,
        "connections": 2,
        "active": 1,
        "blocked": 0,
        "waits": [],
        "db_bytes": 1024,
        "deadlocks": 0,
        "queue_bytes": 128,
        "archive_bytes": 128,
        "dead_tuples": 0,
        "autovacuum": 0,
        "public_bytes": 768,
        "mib": 4096,
        "available_disk": 10 * 1024 ** 3,
        "iowait": 0.0,
        "swap": 0,
        "stages": stages,
        "procs": {},
    }


def _docker_reading(t: float, mono: float | None = None) -> dict[str, object]:
    record: dict[str, object] = {
        "t": t,
        "reading": {"CPUPerc": "2.50%", "MemUsage": "128MiB / 4GiB", "BlockIO": "0B / 0B"},
    }
    if mono is not None:
        record["mono"] = mono
    return record


class TestSchemaVerification:
    @pytest.mark.asyncio
    async def test_current_after_source_requires_exact_0021_and_rejects_0019_and_0020(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(compare, "ROOT", REPO_ROOT)
        args = SimpleNamespace(side="after")

        assert compare.expected_schema(args) == "0021_stt_operation_checkpoint"
        assert await compare.verify_schema(_FakeSchemaDb(["0021_stt_operation_checkpoint"]), args) == (
            "0021_stt_operation_checkpoint"
        )

        for wrong in (
            ["0019_pipeline_references"],
            ["0020_pipeline_message_handoff"],
            ["0016_pipeline_failed_stages"],
            [],
            ["0020_pipeline_message_handoff", "0021_stt_operation_checkpoint"],
        ):
            with pytest.raises(RuntimeError, match="expected 0021_stt_operation_checkpoint"):
                await compare.verify_schema(_FakeSchemaDb(wrong), args)

    @pytest.mark.asyncio
    async def test_extracted_after_source_matches_its_own_head_and_rejects_newer_db(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _write_alembic_chain(tmp_path, ["0016_pipeline_failed_stages", "0019_pipeline_references"])
        monkeypatch.setattr(compare, "ROOT", tmp_path)
        args = SimpleNamespace(side="after")

        assert compare.expected_schema(args) == "0019_pipeline_references"
        assert await compare.verify_schema(_FakeSchemaDb(["0019_pipeline_references"]), args) == (
            "0019_pipeline_references"
        )
        for wrong in (["0020_pipeline_message_handoff"], ["0021_stt_operation_checkpoint"]):
            with pytest.raises(RuntimeError, match="expected 0019_pipeline_references"):
                await compare.verify_schema(_FakeSchemaDb(wrong), args)

    @pytest.mark.asyncio
    async def test_before_source_requires_exact_0016_and_rejects_mismatch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        baseline = tmp_path / "baseline-src"
        _write_alembic_chain(baseline, ["0016_pipeline_failed_stages"])
        monkeypatch.setattr(compare, "OUT", tmp_path)
        args = SimpleNamespace(side="before")

        assert compare.expected_schema(args) == "0016_pipeline_failed_stages"
        assert await compare.verify_schema(_FakeSchemaDb(["0016_pipeline_failed_stages"]), args) == (
            "0016_pipeline_failed_stages"
        )
        with pytest.raises(RuntimeError, match="expected 0016_pipeline_failed_stages"):
            await compare.verify_schema(_FakeSchemaDb(["0019_pipeline_references"]), args)

    def test_rejects_before_source_with_non_0016_head_and_multiple_heads(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        baseline = tmp_path / "baseline-src"
        _write_alembic_chain(baseline, ["0019_pipeline_references"])
        monkeypatch.setattr(compare, "OUT", tmp_path)
        with pytest.raises(RuntimeError, match="Unexpected before source schema"):
            compare.expected_schema(SimpleNamespace(side="before"))

        multi_root = tmp_path / "multi"
        api_dir = _write_alembic_chain(multi_root, ["0019_pipeline_references"])
        (api_dir / "alembic" / "versions" / "0020_branch.py").write_text(
            'revision = "0020_branch"\ndown_revision = None\nbranch_labels = None\ndepends_on = None\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(compare, "ROOT", multi_root)
        with pytest.raises(RuntimeError, match="single Alembic head"):
            compare.expected_schema(SimpleNamespace(side="after"))


class TestWallClockRollbackAlignment:
    def test_rate_run_preserves_k6_deadlines_and_monotonic_latencies_across_wall_rollback(
        self,
        tmp_path: Path,
    ) -> None:
        anchor_wall = 1000.0
        anchor_mono = 100.0
        duration = 60
        count = 3
        # Wall clock steps backward by 8s at elapsed=25s, distorting raw wall start/end/terminal.
        def wall_at(elapsed: float) -> float:
            jump = -8.0 if elapsed >= 25.0 else 0.0
            return anchor_wall + elapsed + jump

        samples = [
            _make_sample_row(t=wall_at(i), mono=anchor_mono + i, registered=count, ready=count)
            for i in range(duration + 12)
        ]
        _write_jsonl(tmp_path / "samples.jsonl", samples)
        _write_jsonl(
            tmp_path / "docker.jsonl",
            [_docker_reading(wall_at(i), mono=anchor_mono + i) for i in range(duration + 12)],
        )
        _write_jsonl(
            tmp_path / "events.jsonl",
            [
                {"pid": 1, "stage": "NORMALIZE_VIDEO", "key": "1", "op": "start", "t": anchor_mono + 1.0},
                {"pid": 1, "stage": "NORMALIZE_VIDEO", "key": "1", "op": "end", "t": anchor_mono + 2.0, "outcome": "SUCCEEDED"},
            ],
        )

        # k6 scheduled deadlines at 0s, 20s, 40s; actual launch lags 10ms, 20ms, 30ms; HTTP 40ms each; READY +5s/+6s/+7s.
        specs = [
            (0, "v0", "t0", 0.0, 0.01, 0.05, 5.0),
            (1, "v1", "t1", 20.0, 20.02, 20.06, 35.0),
            (2, "v2", "t2", 40.0, 40.03, 40.07, 65.0),
        ]
        k6_rows = []
        ingress_rows = []
        terminal = {}
        for index, video, trace, due_rel, start_rel, end_rel, ready_rel in specs:
            k6_rows.append(
                {
                    "index": index,
                    "due": anchor_wall + due_rel,
                    "start": wall_at(start_rel),
                    "end": wall_at(end_rel),
                    "status": 202,
                    "video": video,
                    "trace": trace,
                    "echo": True,
                }
            )
            ingress_rows.append(
                {
                    "trace": trace,
                    "start": anchor_mono + start_rel,
                    "end": anchor_mono + end_rel,
                    "status": 202,
                }
            )
            terminal[video] = {
                "t": wall_at(ready_rel),
                "mono": anchor_mono + ready_rel,
                "status": "READY",
                "failed": None,
                "code": None,
            }

        _write_jsonl(tmp_path / "k6-requests.log", k6_rows)
        _write_jsonl(tmp_path / "ingress-clock.jsonl", ingress_rows)
        result = {
            "args": {"side": "after", "rate": 3, "duration": duration, "count": count},
            "start": anchor_wall,
            "mono": anchor_mono,
            "sent_end": wall_at(40.07),
            "sent_end_mono": anchor_mono + 40.07,
            "drained": wall_at(66.0),
            "drained_mono": anchor_mono + 66.0,
            "timeout": False,
            "warm": {"seconds": 1.0, "video": "warm"},
            "ingress": {"code": 0, "dropped": 0, "submitted": count},
            "terminal": terminal,
            "peaks": {},
            "deadlocks": 0,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {},
            "calls": {},
            "lost": 0,
            "duplicates": {},
            "stuck": 0,
            "incomplete": 0,
            "orphan": 0,
            "queues": {},
            "cleanup_seconds": 0.1,
        }
        (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (tmp_path / "work.json").write_text(
            json.dumps([{"query": "WITH following AS MATERIALIZED (SELECT 1)", "calls": 66, "total_exec_time": 132.0}]),
            encoding="utf-8",
        )

        stats, sample, _timeline = compare_stats.metrics_for_run(tmp_path)

        assert stats["generator_ok"] is True
        assert sample["http_ms"] == pytest.approx([50.0, 60.0, 70.0])
        assert sample["total"] == pytest.approx([5.0, 15.0, 25.0])
        assert stats["launch_ms"]["p50"] == pytest.approx(20.0)
        assert stats["goodput"] == pytest.approx(1 / 30)
        assert stats["recovered"] == 1
        assert stats["recovery"] == pytest.approx(6.0)
        assert stats["wall_drift_ms"] == pytest.approx(-8000.0)
        # k6 scheduled deadlines stay untouched in videos.csv.
        videos_csv = (tmp_path / "videos.csv").read_text(encoding="utf-8").splitlines()
        assert len(videos_csv) == count + 1
        report_metrics, _minutes = compare_report.trial(tmp_path)
        assert report_metrics["sql.read.calls_per_s"] == pytest.approx(1.0)
        assert report_metrics["sql.read.ms_per_s"] == pytest.approx(2.0)

    def test_burst_run_uses_monotonic_http_and_ready_latencies_across_wall_rollback(
        self,
        tmp_path: Path,
    ) -> None:
        anchor_wall = 2000.0
        anchor_mono = 500.0

        def wall_at(elapsed: float) -> float:
            # Roll wall clock back by 5s right after send so raw wall latencies go negative.
            return anchor_wall + elapsed - (5.0 if elapsed >= 0.05 else 0.0)

        samples = [
            _make_sample_row(t=wall_at(i), mono=anchor_mono + i, registered=2, ready=2)
            for i in range(10)
        ]
        _write_jsonl(tmp_path / "samples.jsonl", samples)
        _write_jsonl(
            tmp_path / "docker.jsonl",
            [_docker_reading(wall_at(i), mono=anchor_mono + i) for i in range(10)],
        )
        _write_jsonl(tmp_path / "events.jsonl", [])
        http_rows = [
            {"trace": "warm", "start": wall_at(-1), "due": wall_at(-1), "end": wall_at(-0.9),
             "monotonic_start": anchor_mono - 1.0, "monotonic_end": anchor_mono - 0.9,
             "status": 202, "video": "warm", "echo": True},
            {"trace": "t1", "start": wall_at(0.0), "due": wall_at(0.0), "end": wall_at(0.1),
             "monotonic_start": anchor_mono + 0.0, "monotonic_end": anchor_mono + 0.1,
             "status": 202, "video": "v1", "echo": True},
            {"trace": "t2", "start": wall_at(0.02), "due": wall_at(0.02), "end": wall_at(0.22),
             "monotonic_start": anchor_mono + 0.02, "monotonic_end": anchor_mono + 0.22,
             "status": 202, "video": "v2", "echo": True},
        ]
        _write_jsonl(tmp_path / "http.jsonl", http_rows)
        result = {
            "args": {"side": "after", "rate": 0, "duration": 180, "count": 2},
            "start": anchor_wall,
            "mono": anchor_mono,
            "sent_end": wall_at(0.22),
            "sent_end_mono": anchor_mono + 0.22,
            "drained": wall_at(4.0),
            "drained_mono": anchor_mono + 4.0,
            "timeout": False,
            "warm": {"seconds": 0.5, "video": "warm"},
            "terminal": {
                "v1": {"t": wall_at(2.0), "mono": anchor_mono + 2.0, "status": "READY", "failed": None, "code": None},
                "v2": {"t": wall_at(4.0), "mono": anchor_mono + 4.0, "status": "READY", "failed": None, "code": None},
            },
            "peaks": {},
            "deadlocks": 0,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {},
            "calls": {},
            "lost": 0,
            "duplicates": {},
            "stuck": 0,
            "incomplete": 0,
            "orphan": 0,
            "queues": {},
            "cleanup_seconds": 0.1,
        }
        (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")

        stats, sample, _timeline = compare_stats.metrics_for_run(tmp_path)

        assert sample["http_ms"] == pytest.approx([100.0, 200.0])
        assert sample["total"] == pytest.approx([2.0, 3.98])
        assert stats["elapsed"] == pytest.approx(4.0)
        assert stats["rps"] == pytest.approx(0.5)
        assert stats["offer_per_s"] == pytest.approx(2 / 0.22)

    def test_wall_only_run_rejects_wall_clock_rollback_instead_of_distorting(
        self,
        tmp_path: Path,
    ) -> None:
        samples = [
            _make_sample_row(t=1000.0, mono=10.0, registered=1, ready=0),
            _make_sample_row(t=998.0, mono=11.0, registered=1, ready=1),
        ]
        _write_jsonl(tmp_path / "samples.jsonl", samples)
        _write_jsonl(tmp_path / "docker.jsonl", [_docker_reading(1000.0), _docker_reading(998.0)])
        _write_jsonl(tmp_path / "events.jsonl", [])
        _write_jsonl(
            tmp_path / "http.jsonl",
            [
                {"trace": "warm", "start": 999.0, "due": 999.0, "end": 999.1, "status": 202, "video": "warm", "echo": True},
                {"trace": "t1", "start": 1000.0, "due": 1000.0, "end": 998.1, "status": 202, "video": "v1", "echo": True},
            ],
        )
        result = {
            "args": {"side": "after", "rate": 0, "duration": 180, "count": 1},
            "start": 1000.0,
            "mono": 10.0,
            "sent_end": 998.1,
            "drained": 998.5,
            "timeout": False,
            "terminal": {"v1": {"t": 998.5, "status": "READY", "failed": None, "code": None}},
        }
        (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")

        with pytest.raises(ValueError, match="Non-increasing"):
            compare_series.export(tmp_path)

    @pytest.mark.asyncio
    async def test_instrumentation_records_monotonic_timestamps_for_ready_http_and_ingress(
        self,
        tmp_path: Path,
    ) -> None:
        # 1) compare.observe_ready stores monotonic timestamp alongside wall timestamp.
        class _FakeReadyDb:
            async def fetch(self, _query: str):
                await asyncio.sleep(0)
                return [{"id": "vid-1", "status": "READY", "failed_stage": None, "failure_code": None}]

        terminal: dict[str, dict[str, object]] = {}
        await compare.observe_ready(_FakeReadyDb(), tmp_path, terminal, exclude="warm")
        assert "mono" in terminal["vid-1"]
        terminal_log = json.loads((tmp_path / "terminal.jsonl").read_text(encoding="utf-8").strip())
        assert terminal_log["mono"] == pytest.approx(terminal["vid-1"]["mono"])

        # 2) Exercise real compare_api.record_response and ingress.IngressClock in core-api/.venv.
        core_api_dir = REPO_ROOT / "services" / "core-api"
        core_python = core_api_dir / ".venv" / "bin" / "python"
        scale_out_dir = Path(compare.__file__).resolve().parent
        probe = """
import asyncio, io, json, sys
from pathlib import Path
from types import SimpleNamespace
import compare_api
import ingress

out_dir = Path(sys.argv[1])
buf = io.StringIO()
resp = SimpleNamespace(
    status_code=202,
    headers={"X-Trace-Id": "trace-1"},
    json=lambda: {"video_id": "vid-1"},
)
compare_api.record_response(buf, "trace-1", 1000.0, resp, monotonic_start=42.5)
(out_dir / "http-probe.json").write_text(buf.getvalue().strip(), encoding="utf-8")

clock_path = out_dir / "ingress-clock.jsonl"

async def dummy_app(_scope, _receive, send):
    await send({"type": "http.response.start", "status": 202, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})

async def run_middleware():
    sent = []
    async def capture(msg):
        await asyncio.sleep(0)
        sent.append(msg)
    mw = ingress.IngressClock(dummy_app, str(clock_path))
    await mw(
        {"type": "http", "headers": [(b"x-trace-id", b"trace-99")]},
        lambda: asyncio.sleep(0),
        capture,
    )
    assert len(sent) == 2

asyncio.run(run_middleware())
"""
        env = dict(
            os.environ,
            PYTHONPATH=f"{core_api_dir}{os.pathsep}{scale_out_dir}",
            PYTHONDONTWRITEBYTECODE="1",
            GOOGLE_APPLICATION_CREDENTIALS="/nonexistent",
            CLOUDSDK_CONFIG="/nonexistent",
        )
        completed = subprocess.run(
            [str(core_python), "-c", probe, str(tmp_path)],
            cwd=core_api_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr

        recorded = json.loads((tmp_path / "http-probe.json").read_text(encoding="utf-8"))
        assert recorded["monotonic_start"] == pytest.approx(42.5)
        assert recorded["monotonic_end"] >= recorded["monotonic_start"]

        ingress_row = json.loads((tmp_path / "ingress-clock.jsonl").read_text(encoding="utf-8").strip())
        assert ingress_row["trace"] == "trace-99"
        assert ingress_row["status"] == 202
        assert ingress_row["end"] >= ingress_row["start"]


class TestLegacyRecordCompatibility:
    def test_legacy_before_0016_burst_record_analyzes_without_monotonic_fields(
        self,
        tmp_path: Path,
    ) -> None:
        samples = [
            _make_sample_row(t=1000.0 + i, mono=10.0 + i, registered=2, ready=min(i, 2), legacy=True)
            for i in range(6)
        ]
        _write_jsonl(tmp_path / "samples.jsonl", samples)
        _write_jsonl(tmp_path / "docker.jsonl", [_docker_reading(1000.0 + i) for i in range(6)])
        _write_jsonl(
            tmp_path / "events.jsonl",
            [
                {"pid": 1, "stage": "NORMALIZE_VIDEO", "key": "k1", "op": "start", "t": 10.2},
                {"pid": 1, "stage": "NORMALIZE_VIDEO", "key": "k1", "op": "end", "t": 11.2, "outcome": "SUCCEEDED"},
            ],
        )
        _write_jsonl(
            tmp_path / "http.jsonl",
            [
                {"trace": "warm", "start": 999.0, "due": 999.0, "end": 999.1, "status": 202, "video": "warm", "echo": True},
                {"trace": "t1", "start": 1000.0, "due": 1000.0, "end": 1000.2, "status": 202, "video": "v1", "echo": True},
                {"trace": "t2", "start": 1000.1, "due": 1000.1, "end": 1000.4, "status": 202, "video": "v2", "echo": True},
            ],
        )
        result = {
            "args": {"side": "before", "rate": 0, "duration": 180, "count": 2},
            "start": 1000.0,
            "mono": 10.0,
            "sent_end": 1000.4,
            "drained": 1004.0,
            "timeout": False,
            "warm": {"seconds": 0.5, "video": "warm"},
            "terminal": {
                "v1": {"t": 1002.0, "status": "READY", "failed": None, "code": None},
                "v2": {"t": 1004.0, "status": "READY", "failed": None, "code": None},
            },
            "peaks": {},
            "deadlocks": 0,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {},
            "calls": {},
            "lost": 0,
            "duplicates": {},
            "stuck": 0,
            "incomplete": 0,
            "orphan": 0,
            "queues": {},
            "cleanup_seconds": 0.1,
        }
        (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (tmp_path / "work.json").write_text(
            json.dumps([{"query": "select * from pgmq.read('NORMALIZE_VIDEO', 120, 1)", "calls": 8, "total_exec_time": 16.0}]),
            encoding="utf-8",
        )

        stats, sample, _timeline = compare_stats.metrics_for_run(tmp_path)
        report_metrics, _minutes = compare_report.trial(tmp_path)

        assert sample["http_ms"] == pytest.approx([200.0, 300.0])
        assert sample["total"] == pytest.approx([2.0, 3.9])
        assert stats["done"] == 2
        assert stats["rps"] == pytest.approx(0.5)
        assert report_metrics["sql.read.calls_per_s"] == pytest.approx(2.0)

    def test_legacy_rate_record_without_ingress_clock_uses_sample_clock_alignment(
        self,
        tmp_path: Path,
    ) -> None:
        duration = 60
        samples = [
            _make_sample_row(t=1000.0 + i * 1.003, mono=100.0 + i, registered=2, ready=2)
            for i in range(duration + 10)
        ]
        _write_jsonl(tmp_path / "samples.jsonl", samples)
        _write_jsonl(
            tmp_path / "docker.jsonl",
            [_docker_reading(1000.0 + i * 1.003) for i in range(duration + 10)],
        )
        _write_jsonl(tmp_path / "events.jsonl", [])
        _write_jsonl(
            tmp_path / "k6-requests.log",
            [
                {"index": 0, "due": 1000.0, "start": 1000.01, "end": 1000.05, "status": 202, "video": "v0", "trace": "t0", "echo": True},
                {"index": 1, "due": 1030.0, "start": 1030.09 + 0.01, "end": 1030.09 + 0.05, "status": 202, "video": "v1", "trace": "t1", "echo": True},
            ],
        )
        result = {
            "args": {"side": "after", "rate": 2, "duration": duration, "count": 2},
            "start": 1000.0,
            "mono": 100.0,
            "sent_end": 1030.14,
            "drained": 1000.0 + 65.0 * 1.003,
            "timeout": False,
            "warm": {"seconds": 0.5, "video": "warm"},
            "ingress": {"code": 0, "dropped": 0, "submitted": 2},
            "terminal": {
                "v0": {"t": 1000.0 + 10.0 * 1.003, "status": "READY", "failed": None, "code": None},
                "v1": {"t": 1000.0 + 45.0 * 1.003, "status": "READY", "failed": None, "code": None},
            },
            "peaks": {},
            "deadlocks": 0,
            "attempts": {"normalize": 0, "stt": 0, "vision": 0, "embed": 0},
            "repeated": {},
            "calls": {},
            "lost": 0,
            "duplicates": {},
            "stuck": 0,
            "incomplete": 0,
            "orphan": 0,
            "queues": {},
            "cleanup_seconds": 0.1,
        }
        (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")

        stats, sample, _timeline = compare_stats.metrics_for_run(tmp_path)

        assert stats["generator_ok"] is True
        assert sample["total"] == pytest.approx([10.0, 15.0], abs=1e-3)
        assert stats["recovery"] == pytest.approx(5.0, abs=1e-3)
        assert stats["goodput"] == pytest.approx(1 / 30)
