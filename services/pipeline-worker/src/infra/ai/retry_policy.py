from collections.abc import Awaitable, Callable

import httpx
from google.api_core.exceptions import GoogleAPICallError


SleepCallable = Callable[[float], Awaitable[None]]
JitterCallable = Callable[[], float]

_JITTER_RATIO = 0.25
_MAX_BACKOFF_EXPONENT = 5
_TRANSIENT_CLIENT_ERRORS = {408, 425, 429}
DELIVERY_LIMIT_EXCEEDED_CODE = "DELIVERY_LIMIT_EXCEEDED"
INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE = "INTERRUPTED_HANDOFF_LIMIT_EXCEEDED"


def exponential_backoff_with_jitter(attempt_index: int, jitter_value: float) -> float:
    return (2**attempt_index) * (1 + (jitter_value * _JITTER_RATIO))


def delivery_delay_seconds(read_count: int) -> int:
    exponent = min(max(0, read_count - 1), _MAX_BACKOFF_EXPONENT)
    return int(exponential_backoff_with_jitter(exponent, 0))


def is_retryable(error: Exception) -> bool:
    retryable = getattr(error, "retryable", None)
    if isinstance(retryable, bool):
        return retryable
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    elif isinstance(error, GoogleAPICallError) and error.code is not None:
        status = int(error.code)
    else:
        return not isinstance(error, (ValueError, TypeError, KeyError, FileNotFoundError))
    return status >= 500 or status in _TRANSIENT_CLIENT_ERRORS


def stage_failure_code(error: Exception) -> str:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and code.isupper() else type(error).__name__
