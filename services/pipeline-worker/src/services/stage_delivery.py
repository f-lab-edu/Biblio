from collections.abc import Awaitable, Callable

from src.infra.ai.retry_policy import (
    DELIVERY_LIMIT_EXCEEDED_CODE,
    INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
    is_retryable,
    stage_failure_code,
)
from src.infra.queue.consumer import StageDispatchContext, StageHandlerResult


async def execute_stage(
    context: StageDispatchContext,
    *,
    max_delivery_attempts: int,
    max_interrupted_handoffs: int | None = None,
    execute: Callable[[], Awaitable[StageHandlerResult | None]],
    fail: Callable[..., Awaitable[bool]],
) -> StageHandlerResult:
    handoff_limit = (
        max_delivery_attempts
        if max_interrupted_handoffs is None
        else max_interrupted_handoffs
    )
    if context.read_count > max_delivery_attempts:
        failure_code = DELIVERY_LIMIT_EXCEEDED_CODE
    elif context.handoff_count > handoff_limit:
        failure_code = INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
    else:
        try:
            return await execute() or StageHandlerResult("SUCCEEDED")
        except Exception as error:
            if context.read_count < max_delivery_attempts and is_retryable(error):
                raise
            failure_code = stage_failure_code(error)

    failed = await fail(
        context.message,
        message_id=context.message_id,
        failure_code=failure_code,
    )
    if not failed:
        return StageHandlerResult("SKIPPED", reason="stale_during_failure")
    return StageHandlerResult("FAILED", failure_code=failure_code)
