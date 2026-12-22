"""Burst submission, production workers and per-ID durability checks."""
import argparse
import asyncio
import json
import os
import resource
import shutil
import signal
import sys
import time
from collections import Counter, defaultdict
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg

from tools.contention import run
from .safety import (
    DSN, OUT, ROOT, ROLE_LIMITS, active_requests, check_memory, guarded_db, limited_login, monitor,
    submission_counts,
)


async def seed(db, ids, user):
    for offset in range(0, len(ids), 1000):
        check_memory()
        await db.execute("""
            with inserted as (
                insert into video(id,user_id,title,category,input_type,status,storage_path)
                select id, $2,'burst','IT','LOCAL_FILE','UPLOADED',id::text from unnest($1::uuid[]) id
                returning id
            )
            select pgmq.send_batch('PREPROCESS_REQUEST',array_agg(jsonb_build_object(
                'message_type','PREPROCESS_REQUEST','payload_version','v2',
                'trace_id',gen_random_uuid(),'attempt',1,'issued_at',now(),'video_ids',jsonb_build_array(id))))
            from inserted
        """, ids[offset:offset+1000], user)


async def start(folder, scenario, config):
    with (folder / "worker.log").open("ab") as log:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tools.scale_out.worker", str(folder), scenario, json.dumps(config),
            stdout=log, stderr=log,
        )


async def start_worker(args, folder, index):
    check_memory()
    config = dict(args.config)
    if args.roles:
        config["worker_queues"] = args.roles[index % len(args.roles)].split("+")
    return await start(folder, args.scenario, config)


async def expand_workers(args, folder, workers, total):
    for index in range(len(workers), total):
        workers.append(await start_worker(args, folder, index))


def read_events(folder):
    path = folder / "events.jsonl"
    if path.exists():
        with path.open() as stream:
            for index, line in enumerate(stream):
                if index % 8192 == 0:
                    check_memory()
                if line.endswith("\n"):
                    yield json.loads(line)


def _detect_handoff(
    event,
    identity,
    pid,
    in_flight,
    last_ended,
    seen_handoff,
    seen_read_ct,
    kill_sent,
):
    raw_handoff = event.get("handoff_count")
    raw_read_ct = event.get("read_ct")
    prev_read_ct = seen_read_ct.get(identity)
    read_ct_increased = (
        raw_read_ct is not None
        and prev_read_ct is not None
        and int(raw_read_ct) > prev_read_ct
    )
    if raw_read_ct is not None:
        seen_read_ct[identity] = max(prev_read_ct or 0, int(raw_read_ct))

    if raw_handoff is not None:
        handoff_ct = int(raw_handoff)
        prev_handoff = seen_handoff.get(identity, 0)
        if handoff_ct > prev_handoff:
            seen_handoff[identity] = handoff_ct
            in_flight[identity].difference_update({p for p in in_flight[identity] if p != pid})
            last_ended.pop(identity, None)
            return handoff_ct - prev_handoff

    interrupted_peers = {p for p in in_flight[identity] if p != pid}
    if interrupted_peers:
        in_flight[identity].difference_update(interrupted_peers)
        last_ended.pop(identity, None)
        return 1

    previous = last_ended.get(identity)
    if previous is not None and not read_ct_increased:
        prev_pid, prev_outcome, ended_at = previous
        was_signaled = prev_pid in kill_sent and ended_at >= kill_sent[prev_pid]
        if prev_pid != pid and (prev_outcome == "cancelled" or was_signaled):
            last_ended.pop(identity, None)
            return 1

    return 0


def analyze(folder, kills):
    active, peak = defaultdict(set), Counter()
    calls, repeated, seen, skipped, handoffs = Counter(), Counter(), set(), Counter(), Counter()
    in_flight = defaultdict(set)
    last_ended, seen_handoff, seen_read_ct = {}, {}, {}
    stops = {k["pid"]: k["exit"] for k in kills}
    kill_sent = {k["pid"]: k["sent"] for k in kills if "sent" in k}
    replacements = {k["replacement_pid"]: k for k in kills if "replacement_pid" in k}
    for event in sorted(read_events(folder), key=lambda item: item["t"]):
        if event["op"] == "worker":
            continue
        op, stage, pid = event["op"], event["stage"], event["pid"]
        key = (pid, event["key"])
        identity = stage, event["key"]
        if op in ("start", "skip"):
            if replacement := replacements.pop(pid, None):
                replacement["replacement_first_work_ms"] = round((event["t"] - replacement["sent"]) * 1000, 2)
            for kill in kills:
                if (event["t"] >= kill["sent"] and event["key"] == kill["key"]
                        and stage == kill["stage"] and pid != kill["pid"]):
                    kill.setdefault("resume_ms", round((event["t"] - kill["sent"]) * 1000, 2))
                    kill.setdefault("handoff", event.get("reason", op))
        if op in ("start", "call", "skip"):
            handoffs[stage] += _detect_handoff(
                event, identity, pid, in_flight, last_ended,
                seen_handoff, seen_read_ct, kill_sent,
            )
        if op == "skip":
            skipped[stage] += 1
        elif op in ("start", "call"):
            active[stage] = {pair for pair in active[stage] if stops.get(pair[0], float("inf")) > event["t"]}
            active[stage].add(key)
            peak[stage] = max(peak[stage], len(active[stage]))
            calls[stage] += 1
            repeated[stage] += int(identity in seen)
            seen.add(identity)
            in_flight[identity].add(pid)
        else:
            active[stage].discard(key)
            in_flight[identity].discard(pid)
            last_ended[identity] = (pid, event.get("outcome", event.get("status")), event["t"])
    return dict(peaks=peak, calls=calls, repeated=repeated, skipped=skipped, handoffs=handoffs)


async def inject(folder, workers, kills, sig, stage, args):
    marker = folder / "victim.json"
    (folder / ("inject-" + stage)).touch()
    async with asyncio.timeout(35):
        while not marker.exists():
            await asyncio.sleep(.005)
    victim = json.loads(marker.read_text())
    marker.unlink()
    worker = next(w for w in workers if w.pid == victim["pid"])
    victim.update(signal=sig.name, sent=time.monotonic())
    worker.send_signal(sig)
    victim["code"] = await asyncio.wait_for(worker.wait(), 20)
    victim["exit"] = time.monotonic()
    if victim["code"] != (-signal.SIGKILL if sig == signal.SIGKILL else 0):
        raise RuntimeError(f"Unexpected victim exit {victim}")
    if args.replace_killed:
        index = workers.index(worker)
        workers[index] = await start_worker(args, folder, index)
        victim["replacement_pid"] = workers[index].pid
    kills.append(victim)
    print(json.dumps(victim), flush=True)


async def submit_videos(db, folder, user, count, clients):
    api = ROOT / "services/core-api"
    with (folder / "ingress.log").open("wb") as log:
        producer = await asyncio.create_subprocess_exec(
            api / ".venv/bin/python", Path(__file__).with_name("ingress.py"), "batch", str(count),
            str(user), str(clients), cwd=api, env={**os.environ, "PYTHONPATH": "."},
            stdout=asyncio.subprocess.PIPE, stderr=log, start_new_session=True,
        )
        try:
            async with asyncio.timeout(90), asyncio.TaskGroup() as group:
                sampler = group.create_task(monitor(db, seed_stats := {}))
                raw, _ = await producer.communicate()
                sampler.cancel()
            print(json.dumps({"ingress_monitor": seed_stats}), flush=True)
        finally:
            if producer.returncode != 0:
                with suppress(ProcessLookupError):
                    os.killpg(producer.pid, signal.SIGKILL)
                await producer.wait()
    reports = json.loads(raw)
    pairs = {tuple(pair) for _, values in reports for pair in values}
    queued = await db.fetch("""
        SELECT message->'video_ids'->>0, message->>'trace_id' FROM (
            SELECT message FROM pgmq.q_preprocess_request UNION ALL
            SELECT message FROM pgmq.a_preprocess_request
        ) messages JOIN video v ON (message->'video_ids'->>0)::uuid=v.id WHERE v.user_id=$1
    """, user)
    assert len(pairs) == len(queued) == count and pairs == {tuple(row) for row in queued}
    assert len({trace for _, trace in pairs}) == count
    start = min(r["start"] for r, _ in reports)
    end = max(r["end"] for r, _ in reports)
    sample = reports[0][0]
    ingress = dict(seed=count, clients=clients, mode=sample["mode"], policy=sample.get("policy"),
                   sockets=sample.get("sockets"), http_client=sample.get("http_client"), loop=sample.get("loop"),
                   **submission_counts(reports), waves=reports[0][0]["waves"],
                   start=start, end=end, seconds=end-start, rps=count/(end-start))
    if "activity" in sample:
        ingress.update(active_requests(reports))
        assert ingress["server_requests"] == ingress.get("attempts", ingress["requests"])
    print(json.dumps(ingress), flush=True)
    return [UUID(key) for key, _ in pairs], ingress


async def progress(db, folder, done, failed):
    active = await db.fetch("""select queue_name, count(*) from pipeline_consumer_slot
                               where owner is not null group by 1""")
    depth = {q: await db.fetchval(f"select count(*) from pgmq.q_{q.lower()}") for q in run.QUEUES}
    event = dict(t=time.monotonic(), ready=done, failed=failed, active=dict(active), depth=depth)
    with (folder / "progress.jsonl").open("a") as stream:
        print(json.dumps(event), file=stream)
    return event


async def drained(db):
    if await db.fetchval("select exists(select from pipeline_consumer_slot where owner is not null)"):
        return False
    return not await db.fetchval("select exists(" + " union all ".join(
        f"select from pgmq.q_{queue.lower()}" for queue in run.QUEUES
    ) + ")")


async def mark_scale_point(db, folder, workers, args, stats, done, failed, begin):
    samples = stats["scale_points"]
    if len(samples) >= 2 or done * 3 < args.count * (len(samples) + 1):
        return
    elapsed = time.monotonic() - begin
    snapshot = await progress(db, folder, done, failed)
    connected = await db.fetchval("""
        SELECT count(*) FROM pg_stat_activity
        WHERE datname = current_database() AND application_name = 'pipeline-owner'
    """)
    sample = dict(ready=done, elapsed=elapsed, workers=connected, depth=snapshot["depth"])
    samples.append(sample)
    print(json.dumps(dict(scale_point=sample)), flush=True)
    if len(samples) == 1:
        await expand_workers(args, folder, workers, args.workers)


async def watch(db, folder, workers, args, stats, begin):
    kills = stats["kills"]
    next_sample = 0
    while True:
        if any(w.returncode is not None and w.pid not in {k["pid"] for k in kills} for w in workers):
            raise RuntimeError("Worker exited. Inspect worker.log")
        done, failed = await db.fetchrow("""select count(*) filter(where status='READY'),
            count(*) filter(where status='FAILED') from video""")
        if args.start_workers is not None:
            await mark_scale_point(db, folder, workers, args, stats, done, failed, begin)
        if done + failed == args.count and await drained(db):
            stats.update(ready=done, failed=failed)
            return
        if time.monotonic() >= next_sample:
            await progress(db, folder, done, failed)
            next_sample = time.monotonic() + 5
        if len(kills) < args.kills and done >= args.count * (len(kills) + 1) / (args.kills + 2):
            sig = [signal.SIGKILL, signal.SIGTERM][len(kills) % 2]
            target = args.targets[len(kills) % len(args.targets)]
            await inject(folder, workers, kills, sig, target, args)
        await asyncio.sleep(.1)


async def counters(db):
    row = await db.fetchrow("""
        select xact_commit, xact_rollback, deadlocks, blks_read, blks_hit, temp_bytes
        from pg_stat_database where datname=current_database()
    """)
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return dict(row, child_cpu_seconds=usage.ru_utime + usage.ru_stime)


async def verify_results(db, ids, *, single_chunk=True):
    return await db.fetchval("""
        WITH parts AS (
            SELECT pipeline_run_id, count(*) AS n,
                   bool_and(status = 'COMPLETED' AND result_ref IS NOT NULL) AS valid
            FROM pipeline_audio_part GROUP BY 1
        ), frames AS (
            SELECT pipeline_run_id, count(*) AS n FROM pipeline_frame_candidate GROUP BY 1
        ), segments AS (
            SELECT video_id, count(*) AS n FROM transcript_segment GROUP BY 1
        ), chunks AS (
            SELECT w.pipeline_run_id, count(*) AS n, bool_and(
                w.enrichment_status = 'COMPLETED' AND w.embedding_status = 'COMPLETED'
                AND b.status IS NOT DISTINCT FROM 'COMPLETED'
                AND c.id IS NOT NULL AND a.id IS NOT NULL AND e.chunk_id IS NOT NULL
            ) AS valid
            FROM pipeline_chunk_work w
            JOIN pipeline_run r ON w.pipeline_run_id=r.id
            LEFT JOIN pipeline_embedding_batch b ON w.embedding_batch_id=b.batch_id
            LEFT JOIN chunk c ON w.chunk_id=c.id AND r.video_id=c.video_id AND c.chunk_index=w.chunk_index
            LEFT JOIN asset a ON c.keyframe_asset_id=a.id AND r.video_id=a.video_id
            LEFT JOIN vector_index_entry e ON c.id=e.chunk_id AND e.video_id=r.video_id
                AND w.index_name=e.index_name AND w.embedding_model_version=e.embedding_model_version
            GROUP BY 1
        )
        SELECT count(*) FROM unnest($1::uuid[]) requested(id)
        LEFT JOIN video v ON v.id=requested.id
        LEFT JOIN pipeline_run r ON r.video_id=v.id
        LEFT JOIN parts p ON r.id=p.pipeline_run_id
        LEFT JOIN chunks c ON r.id=c.pipeline_run_id
        LEFT JOIN frames f ON r.id=f.pipeline_run_id
        LEFT JOIN segments s ON v.id=s.video_id
        WHERE (v.status='READY' AND r.status='COMPLETED' AND NOT r.is_active
           AND r.normalization_completed AND r.transcript_completed AND r.assembly_completed
           AND p.n=r.total_part_count AND p.n=r.next_part_index AND p.valid
           AND c.n=r.next_chunk_index AND c.valid
           AND (NOT $2::boolean OR (p.n=1 AND f.n=1 AND s.n=1 AND c.n=1))) IS NOT TRUE
    """, ids, single_chunk)


def verify_limits(stats):
    limits = stats["policy"]["queues"]
    for stage, name in (("stt", "TRANSCRIBE_PART"), ("vision", "ENRICH_CHUNK"), ("embed", "EMBED_BATCH")):
        assert 0 < stats["peaks"][stage] <= limits[name]
    for queue, limit in limits.items():
        assert stats["peaks"].get(queue, 0) <= limit
    assert 0 < stats["peak_worker_connections"] <= stats["policy"]["budget"]
    assert stats["peak_workers_admitted"] * (1 + stats["policy"]["pool_size"]) <= stats["policy"]["budget"]
    assert stats["peak_api_admitted"] <= ROLE_LIMITS["api"]
    if os.environ.get("SCALE_ROLE_LIMITS") == "1":
        for name, limit in ROLE_LIMITS.items():
            assert stats[f"peak_{name}_connections"] <= limit


async def live_burst(db, folder, args, workers, stats, user):
    async with asyncio.timeout(60):
        while await db.fetchval("""SELECT count(*) FROM pg_stat_activity
            WHERE datname=current_database() AND application_name='pipeline-owner'""") < len(workers):
            if any(w.returncode is not None for w in workers):
                raise RuntimeError("Worker exited before ingestion")
            await asyncio.sleep(.05)
    async with asyncio.TaskGroup() as group:
        if args.kills:
            group.create_task(inject(folder, workers, stats["kills"], signal.SIGKILL, args.targets[0], args))
        ids, ingress = await submit_videos(db, folder, user, args.count, args.api)
    stats["ingress"] = ingress
    stats["kills_during_ingress"] = sum(
        ingress["start"] <= victim["sent"] <= ingress["end"] for victim in stats["kills"]
    )
    (folder / "videos.json").write_text(json.dumps({str(key): "short" for key in ids}))
    return ids


async def execute(db, folder, args, ids, user):
    stats = dict(count=args.count, workers=args.workers, scenario=args.scenario, roles=args.roles,
                 kills=[], config=args.config, live=args.live, role_limits=os.getenv("SCALE_ROLE_LIMITS") == "1")
    before = await counters(db)
    sample_db = await asyncpg.connect(DSN)
    workers = []
    begin = time.monotonic()
    try:
        async with asyncio.TaskGroup() as group:
            sampler = group.create_task(monitor(sample_db, stats))
            async with asyncio.timeout(args.timeout):
                if args.start_workers is not None:
                    stats.update(start_workers=args.start_workers, scale_points=[])
                await expand_workers(args, folder, workers, args.start_workers or args.workers)
                if args.live:
                    ids = await live_burst(db, folder, args, workers, stats, user)
                await watch(db, folder, workers, args, stats, begin)
                stats["seconds"] = time.monotonic() - begin
                stats["video_per_second"] = stats["ready"] / stats["seconds"]
            sampler.cancel()
    finally:
        await sample_db.close()
        await asyncio.gather(*(run.stop(worker) for worker in workers))
    await audit_results(db, folder, ids, before, stats)
    print(json.dumps(stats), flush=True)
    assert_results(args, stats)


async def verify_replay(db, folder, ids):
    mapping = json.loads((folder / "videos.json").read_text())
    sources = run.load_sources()
    results = await db.fetch("""
        SELECT r.video_id, r.next_chunk_index AS chunks,
            ARRAY(SELECT part_index FROM pipeline_audio_part p
                  WHERE p.pipeline_run_id=r.id ORDER BY part_index) AS parts,
            (SELECT count(*) FROM pipeline_frame_candidate f WHERE f.pipeline_run_id=r.id) AS frames,
            (SELECT count(*) FROM transcript_segment s WHERE s.video_id=r.video_id) AS segments,
            (SELECT count(DISTINCT w.embedding_batch_id) FROM pipeline_chunk_work w
             WHERE w.pipeline_run_id=r.id) AS batches
        FROM pipeline_run r WHERE r.video_id = ANY($1::uuid[])
    """, ids)
    assert len(results) == len(mapping) == len(ids)
    signatures = {}
    per_video = {}
    for row in results:
        video = str(row["video_id"])
        source = mapping[video]
        assert row["parts"] == list(range(sources[source]["part_count"]))
        counts = {key: row[key] for key in ("frames", "segments", "chunks", "batches")}
        assert all(value > 0 for value in counts.values())
        expected = signatures.setdefault(source, counts)
        assert expected == counts, f"Inconsistent replay for {video}"
        per_video[video] = dict(source=source, parts=len(row["parts"]), **counts)
    assert per_video.keys() == mapping.keys()
    (folder / "per-id.json").write_text(json.dumps(per_video, indent=2))
    return len(signatures)


async def verified_archives(db, *, require_trace=True):
    matched = await db.fetchrow("""
        WITH requests AS (
            SELECT (message->'video_ids'->>0)::uuid AS video, message->>'trace_id' AS trace
            FROM pgmq.a_preprocess_request WHERE jsonb_array_length(message->'video_ids')=1
        ), runs AS (
            SELECT r.id, r.video_id::text AS video, r.normalization_message_id, p.trace
            FROM pipeline_run r JOIN requests p ON p.video=r.video_id
        )
        SELECT
          (SELECT count(DISTINCT trace) FROM runs) AS "PREPROCESS_REQUEST",
          (SELECT count(DISTINCT r.id) FROM runs r
           JOIN pgmq.a_normalize_video n ON n.msg_id=r.normalization_message_id
           WHERE (NOT $1::boolean OR n.message->>'trace_id'=r.trace) AND n.message->>'video_id'=r.video
             AND n.message->>'pipeline_run_id'=r.id::text) AS "NORMALIZE_VIDEO",
          (SELECT count(DISTINCT p.audio_part_id) FROM runs r
           JOIN pipeline_audio_part p ON p.pipeline_run_id=r.id
           JOIN pgmq.a_transcribe_part t ON t.msg_id=p.message_id
           WHERE (NOT $1::boolean OR t.message->>'trace_id'=r.trace) AND t.message->>'video_id'=r.video
             AND t.message->>'pipeline_run_id'=r.id::text
             AND t.message->>'audio_part_id'=p.audio_part_id::text) AS "TRANSCRIBE_PART",
          (SELECT count(DISTINCT r.id) FROM runs r
           JOIN pgmq.a_assemble_chunks a ON (a.message->>'pipeline_run_id')::uuid=r.id
           WHERE (NOT $1::boolean OR a.message->>'trace_id'=r.trace) AND a.message->>'video_id'=r.video) AS "ASSEMBLE_CHUNKS",
          (SELECT count(DISTINCT w.chunk_work_id) FROM runs r
           JOIN pipeline_chunk_work w ON w.pipeline_run_id=r.id
           JOIN pgmq.a_enrich_chunk e ON e.msg_id=w.enrichment_message_id
           WHERE (NOT $1::boolean OR e.message->>'trace_id'=r.trace) AND e.message->>'video_id'=r.video
             AND e.message->>'pipeline_run_id'=r.id::text
             AND e.message->>'chunk_work_id'=w.chunk_work_id::text) AS "ENRICH_CHUNK",
          (SELECT count(DISTINCT b.batch_id) FROM runs r
           JOIN pipeline_chunk_work w ON w.pipeline_run_id=r.id
           JOIN pipeline_embedding_batch b ON b.batch_id=w.embedding_batch_id
           JOIN pgmq.a_embed_batch e ON e.msg_id=b.message_id
           WHERE (NOT $1::boolean OR e.message->>'trace_id'=r.trace) AND e.message->>'batch_id'=b.batch_id::text) AS "EMBED_BATCH"
    """, require_trace)
    return dict(matched)


async def audit_results(db, folder, ids, before, stats):
    stats.update(await run.audit(db))
    if stats["scenario"] == "replay":
        stats["distinct_sources"] = await verify_replay(db, folder, ids)
    stats.update(analyze(folder, stats["kills"]))
    stats["policy"] = json.loads(await db.fetchval("select limits from pipeline_worker_policy"))
    stats["incomplete_results"] = await verify_results(db, ids, single_chunk=stats["scenario"] != "replay")
    stats["batches"] = dict(await db.fetch("select status,count(*) from pipeline_embedding_batch group by 1"))
    stats["verified_archive"] = await verified_archives(db)
    stats["archive"] = {q: await db.fetchval(f"select count(*) from pgmq.a_{q.lower()}") for q in run.QUEUES}
    stats.update({k: value - before[k] for k, value in (await counters(db)).items()})
    stats["missing_ids"] = await db.fetchval("""select count(*) from unnest($1::uuid[]) as requested(id)
        where not exists(select from video where video.id=requested.id and status='READY')""", ids)
    stats["remaining"] = {q: await db.fetchval(f"select count(*) from pgmq.q_{q.lower()}") for q in run.QUEUES}


def assert_results(args, stats):
    verify_limits(stats)
    assert stats["incomplete_results"] == 0
    assert stats["ready"] == args.count and not stats["failed"] and not stats["missing_ids"]
    assert not any(stats["duplicates"].values()) and not any(stats["remaining"].values())
    assert all(k.get("resume_ms", -1) >= 0 for k in stats["kills"])
    assert all(k["handoff"] != "start" for k in stats["kills"] if k["target"].startswith("after-"))
    if args.replace_killed:
        assert all(k.get("replacement_first_work_ms", -1) >= 0 for k in stats["kills"])
    if args.require_live_kill:
        assert stats.get("kills_during_ingress", 0) > 0
    assert not stats["deadlocks"] and not stats["running"] and len(stats["kills"]) == args.kills
    assert set(stats["batches"]) == {"COMPLETED"}
    expected = dict(PREPROCESS_REQUEST=args.count, NORMALIZE_VIDEO=args.count,
                    TRANSCRIBE_PART=stats["rows"]["pipeline_audio_part"], ASSEMBLE_CHUNKS=args.count,
                    ENRICH_CHUNK=stats["rows"]["pipeline_chunk_work"], EMBED_BATCH=stats["batches"]["COMPLETED"])
    assert stats["verified_archive"] == expected
    assert stats["archive"] == dict(expected, DELETE_REQUEST=0, PROJECT_DELETE_REQUEST=0)
    if args.scenario != "replay":
        assert set(stats["rows"].values()) == {args.count}
        assert stats["batches"]["COMPLETED"] == args.count


async def main(args):
    if not (args.count > 0 and 16 >= args.workers > args.kills >= 0 and 16 >= args.api >= 0):
        raise ValueError("Need positive work and at least one surviving worker")
    if args.start_workers is not None and not args.kills < args.start_workers <= args.workers:
        raise ValueError("Initial workers must cover injected losses and fit the target fleet")
    if args.live and not args.api:
        raise ValueError("--live requires --api")
    if args.api and args.scenario != "short":
        raise ValueError("The external source fixture requires short media")
    user = uuid4()
    sources = list(run.load_sources())
    ids = [uuid4() for _ in range(args.count)]
    folder = (OUT / args.name).resolve()
    if folder.parent != OUT or not all(c.isalnum() or c in "-_" for c in args.name):
        raise RuntimeError("Invalid name")
    folder.mkdir()
    db = await guarded_db()
    try:
        await run.prepare(db)
        if not await drained(db):
            raise RuntimeError("Unfinished leases")
        async with (
            limited_login(db, "api"),
            limited_login(db, "owner", run.QUEUES),
            limited_login(db, "orm", run.QUEUES),
        ):
            await run_experiment(db, folder, args, user, sources, ids)
    finally:
        await db.close()


def discard_media(folder):
    if folder.resolve() != folder or folder.parent != OUT:
        raise RuntimeError("Unexpected experiment directory")
    for name in ("objects", "workdirs"):
        scratch = folder / name
        if scratch.is_symlink():
            raise RuntimeError("Unexpected link in experiment directory")
        if scratch.is_dir():
            shutil.rmtree(scratch)


async def run_experiment(db, folder, args, user, sources, ids):
    (folder / "workdirs").mkdir()
    try:
        check_memory()
        if args.live:
            ids = []
        elif args.api:
            ids, _ = await submit_videos(db, folder, user, args.count, args.api)
        else:
            started = time.monotonic()
            await seed(db, ids, user)
            duration = time.monotonic() - started
            print(json.dumps(dict(seed=args.count, clients=0, seconds=duration, rps=args.count/duration)), flush=True)
        mapping = {str(key): sources[i % len(sources)] for i, key in enumerate(ids)}
        (folder / "videos.json").write_text(json.dumps(mapping))
        if args.scenario == "ffmpeg":
            proc = await asyncio.create_subprocess_exec("ffmpeg", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-f", "lavfi", "-i",
                "sine=frequency=440", "-t", "1", "-threads", "2", str(folder / "source.mp4"))
            if await asyncio.wait_for(proc.wait(), 20):
                raise RuntimeError("FFmpeg seed failed")
        await execute(db, folder, args, ids, user)
    finally:
        if await db.fetchval("""select exists(select from pg_stat_activity
            where datname=current_database() and application_name='pipeline-owner')"""):
            raise RuntimeError("Cannot clean while worker sessions are active")
        own_ids = await db.fetch("select id from video where user_id=$1", user)
        async with db.transaction():
            cleanup_started = time.monotonic()
            await run.cleanup(db, user, [r["id"] for r in own_ids])
            await db.execute("delete from pipeline_consumer_slot; delete from pipeline_worker_policy")
        print(json.dumps(dict(cleanup_seconds=time.monotonic()-cleanup_started)), flush=True)
    discard_media(folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("count", type=int)
    parser.add_argument("workers", type=int)
    parser.add_argument("--scenario", choices=["short", "ffmpeg", "replay"], default="short")
    parser.add_argument("--config", type=json.loads, default={})
    parser.add_argument("--roles", nargs="+")
    parser.add_argument("--start-workers", type=int, help="Grow to the target at one third READY")
    parser.add_argument("--api", type=int, default=0)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--require-live-kill", action="store_true")
    parser.add_argument("--targets", nargs="+", default=["stt"], choices=[
        "stt", "vision", "embed", "after-NORMALIZE_VIDEO", "after-TRANSCRIBE_PART",
        "after-ASSEMBLE_CHUNKS", "after-ENRICH_CHUNK", "after-EMBED_BATCH",
    ])
    parser.add_argument("--kills", type=int, default=0)
    parser.add_argument("--replace-killed", action="store_true", help="Start a replacement with the same role after exit")
    parser.add_argument("--timeout", type=int, default=150)
    asyncio.run(main(parser.parse_args()))
