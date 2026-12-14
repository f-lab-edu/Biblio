"""Hold two small groups of unclaimed messages during the live 32,768-video test."""
import argparse
import asyncio
import json
import time

import asyncpg

from .safety import DSN, OUT, check_memory, offline

COUNT = 32768
GROUP = 16
TARGETS = ("after-NORMALIZE_VIDEO", "after-ASSEMBLE_CHUNKS")


def latest(folder):
    path = folder / "progress.jsonl"
    if not path.is_file():
        return 0
    lines = path.read_text().splitlines(keepends=True)
    return next((json.loads(line)["ready"] for line in reversed(lines) if line.endswith("\n")), 0)


def released_by(folder, target):
    if (folder / ("inject-" + target)).exists():
        return True
    with (OUT / (folder.name + ".log")).open() as stream:
        return any(line.startswith('{"pid":') and json.loads(line)["target"] == target for line in stream)


async def verify_archive(db, rows, target):
    expected = {row["msg_id"]: row["video"] for row in rows}
    async with asyncio.timeout(90):
        while True:
            check_memory()
            archived = await db.fetch("""
                SELECT msg_id, message->>'video_id' AS video, read_ct
                FROM pgmq.a_normalize_video WHERE msg_id = ANY($1::bigint[])
            """, list(expected))
            if len(archived) == len(rows):
                break
            await asyncio.sleep(.25)
    assert {row["msg_id"]: row["video"] for row in archived} == expected
    assert all(row["read_ct"] == 1 for row in archived)
    print(json.dumps(dict(target=target, verified=len(archived), read_ct=1)), flush=True)


async def hold(folder, target):
    db = await asyncpg.connect(DSN, command_timeout=10, server_settings={"application_name": "scale-lock-probe"})
    try:
        tx = db.transaction()
        await tx.start()
        try:
            rows = await db.fetch("""
                SELECT msg_id, message->>'video_id' AS video FROM pgmq.q_normalize_video
                WHERE vt <= statement_timestamp() ORDER BY vt DESC
                LIMIT $1 FOR UPDATE SKIP LOCKED
            """, GROUP)
            ids = json.loads((folder / "videos.json").read_text())
            if len(ids) != COUNT or len(rows) != GROUP or any(row["video"] not in ids for row in rows):
                raise RuntimeError("Expected pending rows of this experiment only")
            started = time.monotonic()
            print(json.dumps(dict(target=target, start=started, ready=latest(folder),
                                  rows=[dict(row) for row in rows])), flush=True)
            while not released_by(folder, target):
                check_memory()
                await asyncio.sleep(.2)
        finally:
            await tx.rollback()
        print(json.dumps(dict(target=target, released=time.monotonic(), ready=latest(folder))), flush=True)
        await verify_archive(db, rows, target)
    finally:
        await db.close()


async def main(name):
    offline()
    folder = OUT / name
    if not name or not all(c.isalnum() or c in "-_" for c in name) or folder.resolve() != folder:
        raise ValueError("Expected one live experiment name")
    async with asyncio.timeout(4800):
        while latest(folder) < COUNT * 3 // 8:
            await asyncio.sleep(1)
        async with asyncio.TaskGroup() as tasks:
            for target in TARGETS:
                tasks.create_task(hold(folder, target))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    asyncio.run(main(parser.parse_args().name))
