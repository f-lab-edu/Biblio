"""Fixed loopback-only workload. Compare the cost of two local HTTP clients."""
import asyncio
import os
import time
from contextlib import asynccontextmanager

import httpx

from safety import loopback_listener


@asynccontextmanager
async def httpx_client(port, sockets):
    limit = asyncio.Semaphore(sockets)
    limits = httpx.Limits(max_connections=sockets, max_keepalive_connections=sockets)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", limits=limits, trust_env=False, timeout=60,
    ) as client:
        async def post(*args, **kwargs):
            async with limit:
                return await client.post(*args, **kwargs)
        yield post


async def fixed_post(reader, writer, endpoint, headers, content):
    # Only the two local JSON routes with a Content-Length response are exercised here.
    if endpoint not in {"/api/v1/videos", "/api/v1/videos/batch"}:
        raise ValueError("Unsupported local route")
    prefix = (
        f"POST {endpoint} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Authorization: {headers['Authorization']}\r\nX-Trace-Id: {headers['X-Trace-Id']}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(content)}\r\n\r\n"
    )
    writer.write(prefix.encode("ascii") + content)
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    status_line, *lines = head.rstrip().split(b"\r\n")
    fields = httpx.Headers([tuple(line.split(b": ", 1)) for line in lines])
    length = int(fields["content-length"])
    if "transfer-encoding" in fields or not 0 <= length <= 1_048_576:
        raise ValueError("Unexpected local response framing")
    body = await reader.readexactly(length)
    return httpx.Response(int(status_line.split()[1]), headers=fields, content=body)


@asynccontextmanager
async def streaming_client(port, sockets):
    idle = asyncio.LifoQueue(maxsize=sockets)
    for _ in range(sockets):
        idle.put_nowait(None)

    async def post(endpoint, *, headers, content):
        connection = await idle.get()
        try:
            async with asyncio.timeout(60):
                if connection is None:
                    connection = await asyncio.open_connection("127.0.0.1", port)
                return await fixed_post(*connection, endpoint, headers, content)
        except BaseException:
            if connection is not None:
                connection[1].close()
                connection = None
            raise
        finally:
            idle.put_nowait(connection)

    try:
        yield post
    finally:
        while not idle.empty():
            connection = idle.get_nowait()
            if connection is not None:
                writer = connection[1]
                writer.close()
                await writer.wait_closed()


def tracked_requests(app, stats):
    activity = stats["activity"] = []

    async def track(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        activity.append((time.monotonic_ns(), 1))
        try:
            return await app(scope, receive, send)
        finally:
            activity.append((time.monotonic_ns(), -1))

    return track


@asynccontextmanager
async def http_client(app, mode, stats):
    if mode.startswith("asgi"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://offline") as client:
            try:
                yield client.post
            finally:
                await app.state.container.close()
        return

    import uvicorn

    sockets = int(os.getenv("INGEST_SOCKETS", "64"))
    if not 1 <= sockets <= 1024:
        raise ValueError("Invalid number of local TCP connections")
    stats["sockets"] = sockets
    client_name = os.getenv("INGEST_HTTP_CLIENT", "httpx")
    if client_name not in {"httpx", "stream"}:
        raise ValueError("Invalid local HTTP client")
    stats["http_client"] = client_name
    if os.getenv("INGEST_TRACK_ACTIVE") == "1":
        app = tracked_requests(app, stats)
    server = uvicorn.Server(uvicorn.Config(
        app, log_config=None, access_log=False, server_header=False, date_header=False,
        lifespan="on", timeout_keep_alive=60, timeout_graceful_shutdown=10,
    ))
    with loopback_listener() as listener:
        port = listener.getsockname()[1]
        stats["loopback_port"] = port
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if serving.done():
                        serving.result()
                        raise RuntimeError("Uvicorn failed to start")
                    await asyncio.sleep(.01)
            sender = streaming_client if client_name == "stream" else httpx_client
            async with sender(port, sockets) as post:
                yield post
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=20)
