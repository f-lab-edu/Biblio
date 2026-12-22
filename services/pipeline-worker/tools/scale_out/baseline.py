"""Run against the original scheduler at dda96d8."""
import asyncio
import json
import time
from uuid import uuid4

from loguru import logger
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.infra.queue.transactional_pgmq import TransactionalPGMQPublisher
from .safety import URL, guarded_db, monitor


async def run(db, scheduler, size):
    user = uuid4()
    stats = {"backlog": size}
    try:
        await db.execute("""
            with vids as (
                insert into video(user_id,title,category,input_type,status)
                select $1,'scale-out','IT','LOCAL_FILE','PROCESSING' from generate_series(1,$2::int)
                returning id
            )
            insert into pipeline_run(video_id,pipeline_version,normalization_ready_at)
            select id,'work-unit-v1',now() from vids
        """, user, size)
        durations = []
        for _ in range(12):
            start = time.perf_counter()
            assert await scheduler.dispatch_ready_work("NORMALIZE_VIDEO", 1, trace_id=uuid4()) == 1
            durations.append(time.perf_counter() - start)
            if len(durations) < 12:
                await db.execute("""update pipeline_run set normalization_status='COMPLETED'
                    where normalization_status='DISPATCHED'""")
                await db.execute("select pgmq.delete('NORMALIZE_VIDEO',msg_id) from pgmq.q_normalize_video")
        stats.update(single_ms=[round(1000*d, 2) for d in durations])
        start = time.perf_counter()
        async with asyncio.TaskGroup() as tasks:
            sample = tasks.create_task(monitor(db, stats))
            result = await asyncio.gather(*(scheduler.dispatch_ready_work(
                "NORMALIZE_VIDEO", 1, trace_id=uuid4()) for _ in range(1000)))
            stats["contended_s"] = time.perf_counter() - start
            sample.cancel()
        stats["additional_published"] = sum(result)
        stats["queue_depth"] = await db.fetchval("select count(*) from pgmq.q_normalize_video")
        print(json.dumps(stats), flush=True)
    finally:
        async with db.transaction():
            await db.execute("""delete from pgmq.q_normalize_video q using video v
                where (q.message->>'video_id')::uuid=v.id and v.user_id=$1""", user)
            await db.execute("delete from video where user_id=$1", user)


async def main():
    try:
        from src.infra.db.pipeline_dispatch_unit_of_work import SqlAlchemyPipelineDispatchUnitOfWork
        from src.services.pipeline_work_scheduler import PipelineWorkScheduler
    except ImportError as error:
        raise SystemExit("This historical probe requires pipeline-worker at dda96d8.") from error

    logger.remove()
    db = await guarded_db()
    engine = create_async_engine(URL, pool_size=8, max_overflow=0)
    scheduler = PipelineWorkScheduler(SqlAlchemyPipelineDispatchUnitOfWork(
        async_sessionmaker(engine, expire_on_commit=False), TransactionalPGMQPublisher()))
    try:
        if await db.fetchval("select count(*) from pgmq.q_normalize_video"):
            raise RuntimeError("Nonempty queue")
        for size in (100, 1000, 10000, 30000):
            await run(db, scheduler, size)
    finally:
        await engine.dispose()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
