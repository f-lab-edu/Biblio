from uuid import UUID, uuid4

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.common.logging import error as log_error
from src.common.logging import info as log_info


def coerce_uuid(value: str | None) -> UUID:
    if not value:
        return uuid4()
    try:
        return UUID(value)
    except (ValueError, TypeError):
        return uuid4()


class TraceIdMiddleware:
    """Assigns a trace_id to request.state and reflects it in response headers.

    Header key: X-Trace-Id
    """

    header_name = "X-Trace-Id"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        # Prefer existing state/header; ensure UUID format
        raw = getattr(request.state, "trace_id", None) or request.headers.get(self.header_name)
        trace_id = coerce_uuid(raw)
        request.state.trace_id = str(trace_id)

        async def send_traced(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[self.header_name] = str(trace_id)
                log_info(
                    "http.request.completed",
                    trace_id=str(trace_id),
                    method=request.method,
                    path=scope["path"],
                    status_code=message["status"],
                    user_id=getattr(request.state, "user_id", None),
                    video_id=getattr(request.state, "video_id", None),
                )
            await send(message)

        try:
            await self.app(scope, receive, send_traced)
        except Exception:
            log_error(
                "http.request.failed",
                trace_id=str(trace_id),
                method=request.method,
                path=scope["path"],
                user_id=getattr(request.state, "user_id", None),
                video_id=getattr(request.state, "video_id", None),
            )
            raise
