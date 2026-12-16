from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from src.infra.db.models import PipelineAudioPartModel, PipelineRunModel, VideoModel
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.worker_session import WorkerSession
from src.telemetry.performance_sampler import (
    CgroupCounters,
    ProcessCounters,
    _queue_sample_sql,
    cgroup_counters,
    collect_cgroup_sample,
    collect_process_sample,
    collect_queue_sample,
    collect_stage_work_samples,
    performance_sampler_coroutines,
    run_queue_sampler,
    run_stage_work_sampler,
)
from src.utils.logging import get_logger


class _MappingResult:
    def __init__(self, row: dict[str, object]) -> None:
        self._row = row

    def one(self) -> dict[str, object]:
        return self._row


class _ExecuteResult:
    def __init__(self, row: dict[str, object]) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return _MappingResult(self._row)


class _DiagnosticSession:
    def __init__(
        self,
        handler: Callable[[str], Awaitable[dict[str, object]]],
        queries: list[str],
    ) -> None:
        self._handler = handler
        self._queries = queries

    async def execute(self, statement: Any) -> _ExecuteResult:
        sql_text = str(statement)
        self._queries.append(sql_text)
        row = await self._handler(sql_text)
        return _ExecuteResult(row)

    async def __aenter__(self) -> "_DiagnosticSession":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _DiagnosticSessionFactory:
    def __init__(
        self,
        handler: Callable[[str], Awaitable[dict[str, object]]] | None = None,
    ) -> None:
        self.queries: list[str] = []
        self._handler = handler or self._default_row

    @staticmethod
    async def _default_row(_query: str) -> dict[str, object]:
        # Async interface required by _DiagnosticSession.execute.
        await asyncio.sleep(0)
        return {
            "timestamp_utc": datetime(2026, 8, 14, 12, 0, tzinfo=UTC),
            "ready_count": 3,
            "invisible_count": 2,
            "oldest_message_age_seconds": 7.5,
        }

    def __call__(self) -> _DiagnosticSession:
        return _DiagnosticSession(self._handler, self.queries)


class _OwnerFakeConnection:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = list(rows)
        self.claimed_queries: list[str] = []
        self.ack_args: list[tuple[object, ...]] = []
        self._listeners: list[Any] = []

    def add_termination_listener(self, callback: Any) -> None:
        self._listeners.append(callback)

    async def fetchrow(self, query: str, *_args: object) -> dict[str, object] | None:
        # Async interface required by asyncpg.Connection.
        await asyncio.sleep(0)
        self.claimed_queries.append(query)
        return self._rows.pop(0) if self._rows else None

    async def fetchval(self, _query: str, *args: object) -> bool:
        # Async interface required by asyncpg.Connection.
        await asyncio.sleep(0)
        self.ack_args.append(args)
        return True


def test_collect_queue_sample_counts_ready_and_invisible_messages() -> None:
    session_factory = _DiagnosticSessionFactory()

    sample = asyncio.run(collect_queue_sample(session_factory, "PREPROCESS_REQUEST"))

    assert sample.ready_count == 3
    assert sample.invisible_count == 2
    assert sample.oldest_message_age_seconds == pytest.approx(7.5)
    assert len(session_factory.queries) == 1
    query = session_factory.queries[0]
    assert 'pgmq."q_preprocess_request"' in query
    assert "queue.vt <= observed.sampled_at" in query
    assert "FROM observed" in query
    assert "LEFT JOIN" in query


def test_collect_queue_sample_rejects_worker_session_without_marking_lost() -> None:
    owner = WorkerSession(_OwnerFakeConnection([]), owner=17)

    with pytest.raises(TypeError, match="WorkerSession"):
        asyncio.run(collect_queue_sample(owner, "NORMALIZE_VIDEO"))
    with pytest.raises(TypeError, match="WorkerSession"):
        performance_sampler_coroutines(
            queue_session_factory=owner,
            queue_names=("NORMALIZE_VIDEO",),
            stage_session_factory=None,
            queue_interval_seconds=0.0,
            process_interval_seconds=0.0,
        )

    assert not owner.lost.is_set()


def test_queue_sample_sql_rejects_untrusted_identifier() -> None:
    with pytest.raises(ValueError, match="Unsupported PGMQ queue name"):
        _queue_sample_sql('PREPROCESS_REQUEST"; DROP TABLE video; --')


def test_collect_process_sample_calculates_cpu_and_current_rss(tmp_path) -> None:
    status_path = tmp_path / "status"
    status_path.write_text("Name:\tpython\nVmRSS:\t2048 kB\n", encoding="utf-8")

    sample = collect_process_sample(
        ProcessCounters(monotonic_seconds=10.0, process_cpu_seconds=2.0),
        ProcessCounters(monotonic_seconds=12.0, process_cpu_seconds=2.5),
        rss_path=status_path,
        now=lambda: datetime(2026, 8, 14, 12, 0, tzinfo=UTC),
    )

    assert sample.cpu_percent == pytest.approx(25.0)
    assert sample.rss_bytes == 2 * 1024 * 1024
    assert sample.memory_bytes == 2 * 1024 * 1024
    assert sample.measurement_scope == "process"


def test_collect_cgroup_sample_uses_container_limits() -> None:
    sample = collect_cgroup_sample(
        CgroupCounters(10.0, 2.0, 1.0, 400, 1000),
        CgroupCounters(12.0, 2.5, 1.0, 500, 1000),
        now=lambda: datetime(2026, 8, 14, 12, 0, tzinfo=UTC),
    )

    assert sample.cpu_percent == pytest.approx(25.0)
    assert sample.memory_bytes == 500
    assert sample.memory_percent == pytest.approx(50.0)
    assert sample.measurement_scope == "container-cgroup-v2"


def test_cgroup_counters_reads_v2_files(tmp_path) -> None:
    cpu_stat = tmp_path / "cpu.stat"
    cpu_max = tmp_path / "cpu.max"
    memory_current = tmp_path / "memory.current"
    memory_max = tmp_path / "memory.max"
    cpu_stat.write_text("usage_usec 2500000\n", encoding="utf-8")
    cpu_max.write_text("100000 100000\n", encoding="utf-8")
    memory_current.write_text("512\n", encoding="utf-8")
    memory_max.write_text("1024\n", encoding="utf-8")

    counters = cgroup_counters(
        cpu_stat_path=cpu_stat,
        cpu_max_path=cpu_max,
        memory_current_path=memory_current,
        memory_max_path=memory_max,
    )

    assert counters is not None
    assert counters.cpu_seconds == pytest.approx(2.5)
    assert counters.allocated_cpu_count == pytest.approx(1.0)
    assert counters.memory_bytes == 512
    assert counters.memory_limit_bytes == 1024


def test_performance_samplers_are_disabled_by_default() -> None:
    session_factory = _DiagnosticSessionFactory()
    assert performance_sampler_coroutines(
        queue_session_factory=session_factory,
        queue_names=("NORMALIZE_VIDEO", "TRANSCRIBE_PART"),
        stage_session_factory=session_factory,
        queue_interval_seconds=0.0,
        process_interval_seconds=0.0,
    ) == []


class TestQueueSamplerIsolation:
    @pytest.mark.asyncio
    async def test_db_failure_logs_and_continues_without_losing_owner_session(self) -> None:
        owner = WorkerSession(_OwnerFakeConnection([]), owner=17)
        attempts = 0
        logged: list[tuple[str, dict[str, object]]] = []

        async def flaky_query(_query: str) -> dict[str, object]:
            nonlocal attempts
            attempts += 1
            await asyncio.sleep(0)
            if attempts == 1:
                raise RuntimeError("diagnostic select failed")
            return {
                "timestamp_utc": datetime(2026, 8, 14, 12, 0, tzinfo=UTC),
                "ready_count": 4,
                "invisible_count": 1,
                "oldest_message_age_seconds": 3.5,
            }

        session_factory = _DiagnosticSessionFactory(flaky_query)
        sleep_calls = 0

        async def stop_after_two_iterations(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            await asyncio.sleep(0)
            if sleep_calls >= 2:
                raise asyncio.CancelledError

        sink_id = get_logger().add(
            lambda message: logged.append(
                (message.record["message"], dict(message.record["extra"]))
            )
        )
        try:
            with pytest.raises(asyncio.CancelledError):
                await run_queue_sampler(
                    session_factory,
                    "NORMALIZE_VIDEO",
                    0.01,
                    sleep=stop_after_two_iterations,
                )
        finally:
            get_logger().remove(sink_id)

        assert attempts == 2
        assert not owner.lost.is_set()
        assert any("queue.sample.failed queue=NORMALIZE_VIDEO" in msg for msg, _ in logged)
        sample_events = [extra for _, extra in logged if extra.get("event_name") == "queue.sample"]
        assert len(sample_events) == 1
        assert sample_events[0]["ready_count"] == 4
        assert sample_events[0]["invisible_count"] == 1
        assert sample_events[0]["oldest_message_age_seconds"] == pytest.approx(3.5)

    @pytest.mark.asyncio
    async def test_timeout_logs_and_continues_without_losing_owner_session(self) -> None:
        owner = WorkerSession(_OwnerFakeConnection([]), owner=17)
        blocked = asyncio.Event()
        logged: list[str] = []

        async def hanging_query(_query: str) -> dict[str, object]:
            await blocked.wait()
            return {}

        session_factory = _DiagnosticSessionFactory(hanging_query)

        async def stop_after_first_timeout(_seconds: float) -> None:
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        sink_id = get_logger().add(lambda message: logged.append(message.record["message"]))
        try:
            with pytest.raises(asyncio.CancelledError):
                await run_queue_sampler(
                    session_factory,
                    "NORMALIZE_VIDEO",
                    0.01,
                    timeout_seconds=0.02,
                    sleep=stop_after_first_timeout,
                )
        finally:
            get_logger().remove(sink_id)

        assert not owner.lost.is_set()
        assert any(
            "queue.sample.failed queue=NORMALIZE_VIDEO reason=timeout" in msg
            for msg in logged
        )

    @pytest.mark.asyncio
    async def test_slow_queue_observation_does_not_block_claim_and_ack(self) -> None:
        enqueued_at = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
        owner_connection = _OwnerFakeConnection(
            [
                {
                    "msg_id": 99,
                    "message": {"message_type": "NORMALIZE_VIDEO"},
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                }
            ]
        )
        owner = WorkerSession(owner_connection, owner=17)
        broker = PGMQBrokerClient(owner)

        observation_started = asyncio.Event()
        release_observation = asyncio.Event()

        async def slow_query(_query: str) -> dict[str, object]:
            observation_started.set()
            await release_observation.wait()
            return {
                "timestamp_utc": enqueued_at,
                "ready_count": 1,
                "invisible_count": 0,
                "oldest_message_age_seconds": 1.0,
            }

        session_factory = _DiagnosticSessionFactory(slow_query)
        sampler_task = asyncio.create_task(
            run_queue_sampler(
                session_factory,
                "NORMALIZE_VIDEO",
                60.0,
                timeout_seconds=5.0,
            )
        )
        try:
            await asyncio.wait_for(observation_started.wait(), timeout=1.0)
            messages = await asyncio.wait_for(broker.consume("NORMALIZE_VIDEO"), timeout=0.5)
            assert len(messages) == 1
            assert messages[0].receipt_handle == "99"
            await asyncio.wait_for(
                broker.ack("NORMALIZE_VIDEO", messages[0].receipt_handle),
                timeout=0.5,
            )
            assert not release_observation.is_set()
            assert not owner.lost.is_set()
            assert owner_connection.ack_args == [("NORMALIZE_VIDEO", 17, 99)]
        finally:
            release_observation.set()
            sampler_task.cancel()
            await asyncio.gather(sampler_task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_stage_work_sampler_logs_timeout_and_continues(self) -> None:
        blocked = asyncio.Event()
        logged: list[str] = []

        async def hanging_stage_query(_query: str) -> dict[str, object]:
            await blocked.wait()
            return {}

        session_factory = _DiagnosticSessionFactory(hanging_stage_query)

        async def stop_after_first_timeout(_seconds: float) -> None:
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        sink_id = get_logger().add(lambda message: logged.append(message.record["message"]))
        try:
            with pytest.raises(asyncio.CancelledError):
                await run_stage_work_sampler(
                    session_factory,
                    0.01,
                    timeout_seconds=0.02,
                    sleep=stop_after_first_timeout,
                )
        finally:
            get_logger().remove(sink_id)

        assert any("stage.work.sample.failed reason=timeout" in msg for msg in logged)


@pytest.mark.asyncio
async def test_stage_work_samples_match_database_state(session_factory) -> None:
    video_id = uuid4()
    run_id = uuid4()
    ready_at = datetime(2026, 8, 14, 11, 59, 50, tzinfo=UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                VideoModel(
                    id=video_id,
                    user_id=uuid4(),
                    title="sample",
                    category="test",
                    input_type="GCS",
                    status="PROCESSING",
                )
            )
            session.add(
                PipelineRunModel(
                    id=run_id,
                    video_id=video_id,
                    pipeline_version="pipeline-v1",
                    normalization_status="RUNNING",
                )
            )
            session.add_all(
                [
                    PipelineAudioPartModel(
                        audio_part_id=uuid4(),
                        pipeline_run_id=run_id,
                        part_index=0,
                        start_ms=0,
                        end_ms=1000,
                        audio_gcs_path="artifacts/part-0.flac",
                        stt_model_version="chirp_3",
                        status="READY",
                        ready_at=ready_at,
                    ),
                    PipelineAudioPartModel(
                        audio_part_id=uuid4(),
                        pipeline_run_id=run_id,
                        part_index=1,
                        start_ms=1000,
                        end_ms=2000,
                        audio_gcs_path="artifacts/part-1.flac",
                        stt_model_version="chirp_3",
                        status="DISPATCHED",
                    ),
                ]
            )

    samples = await collect_stage_work_samples(
        session_factory,
        now=lambda: datetime(2026, 8, 14, 12, 0, tzinfo=UTC),
    )

    transcription = next(
        sample for sample in samples if sample.stage == "TRANSCRIBE_PART"
    )
    assert transcription.ready_count == 1
    assert transcription.dispatched_count == 1
    assert transcription.running_count == 0
    assert transcription.oldest_ready_age_seconds == pytest.approx(10.0)
