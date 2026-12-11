"""Tests for ClaudeLLMAdapter (Anthropic SDK calls are faked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
import httpx2
import pytest

from src.infra.llm.base import LLMAdapterError
from src.infra.llm.claude_adapter import ClaudeLLMAdapter

ANSWER_TEXT = '<ANSWER>답변 [1]</ANSWER><USED_REFS_JSON>{"used_refs":[1]}</USED_REFS_JSON>'
_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _response(
    *,
    text: str = ANSWER_TEXT,
    stop_reason: str = "end_turn",
    stop_details: object | None = None,
) -> SimpleNamespace:
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=1200, output_tokens=80),
    )


def _status_error(error_cls: type[anthropic.APIStatusError], status_code: int) -> Exception:
    return error_cls("error", response=httpx2.Response(status_code, request=_REQUEST), body=None)


def _make_adapter(create: AsyncMock, *, max_retries: int = 1) -> ClaudeLLMAdapter:
    fake_client = SimpleNamespace(
        messages=SimpleNamespace(create=create),
        close=AsyncMock(),
    )
    with patch("src.infra.llm.claude_adapter.anthropic.AsyncAnthropic", return_value=fake_client):
        return ClaudeLLMAdapter(
            model_name="claude-haiku-5-5",
            max_retries=max_retries,
            max_output_tokens=1024,
            effort="low",
        )


class TestClaudeGenerateSuccess:
    async def test_passes_prompts_and_policy_to_sdk(self) -> None:
        create = AsyncMock(return_value=_response())
        adapter = _make_adapter(create)

        await adapter.generate("system instruction", "prompt body", trace_id="trace-1")

        kwargs = create.await_args.kwargs
        assert kwargs["model"] == "claude-haiku-5-5"
        assert kwargs["max_tokens"] == 1024
        assert kwargs["system"] == "system instruction"
        assert kwargs["messages"] == [{"role": "user", "content": "prompt body"}]
        assert kwargs["output_config"] == {"effort": "low"}
        assert "temperature" not in kwargs

    async def test_returns_text_blocks_and_token_usage(self) -> None:
        adapter = _make_adapter(AsyncMock(return_value=_response()))

        result = await adapter.generate("system", "prompt", trace_id="trace-1")

        assert result.text == ANSWER_TEXT
        assert result.input_tokens == 1200
        assert result.output_tokens == 80

    async def test_logs_warning_when_max_tokens_reached(self) -> None:
        adapter = _make_adapter(AsyncMock(return_value=_response(stop_reason="max_tokens")))

        with patch("src.infra.llm.claude_adapter.log_warning") as log_warning:
            result = await adapter.generate("system", "prompt", trace_id="trace-max")

        assert result.text == ANSWER_TEXT
        log_warning.assert_called_once()
        assert log_warning.call_args.args[0] == "claude.max_tokens_reached"
        assert log_warning.call_args.kwargs["trace_id"] == "trace-max"


class TestClaudeGenerateFailure:
    async def test_refusal_raises_non_retryable_error_with_category_logged(self) -> None:
        response = _response(
            text="",
            stop_reason="refusal",
            stop_details=SimpleNamespace(category="cyber"),
        )
        create = AsyncMock(return_value=response)
        adapter = _make_adapter(create)

        with (
            patch("src.infra.llm.claude_adapter.log_warning") as log_warning,
            pytest.raises(LLMAdapterError) as exc_info,
        ):
            await adapter.generate("system", "prompt", trace_id="trace-refusal")

        assert exc_info.value.code == "REFUSED"
        assert exc_info.value.retryable is False
        assert create.await_count == 1
        assert log_warning.call_args.args[0] == "claude.refusal"
        assert log_warning.call_args.kwargs["category"] == "cyber"

    async def test_empty_text_raises_internal_error(self) -> None:
        adapter = _make_adapter(AsyncMock(return_value=_response(text="")))

        with pytest.raises(LLMAdapterError, match="empty response"):
            await adapter.generate("system", "prompt", trace_id="trace-empty")

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (anthropic.APITimeoutError(request=_REQUEST), "TIMEOUT"),
            (anthropic.APIConnectionError(request=_REQUEST), "UNAVAILABLE"),
            (_status_error(anthropic.RateLimitError, 429), "RATE_LIMITED"),
            (_status_error(anthropic.InternalServerError, 503), "UNAVAILABLE"),
        ],
    )
    async def test_retryable_errors_are_retried_then_raised(self, error: Exception, code: str) -> None:
        create = AsyncMock(side_effect=error)
        adapter = _make_adapter(create, max_retries=1)

        with (
            patch("src.common.retry.asyncio.sleep", new=AsyncMock()),
            pytest.raises(LLMAdapterError) as exc_info,
        ):
            await adapter.generate("system", "prompt", trace_id="trace-retry")

        assert exc_info.value.code == code
        assert exc_info.value.retryable is True
        assert create.await_count == 2

    async def test_retry_succeeds_after_transient_error(self) -> None:
        create = AsyncMock(side_effect=[_status_error(anthropic.RateLimitError, 429), _response()])
        adapter = _make_adapter(create, max_retries=1)

        with patch("src.common.retry.asyncio.sleep", new=AsyncMock()):
            result = await adapter.generate("system", "prompt", trace_id="trace-retry")

        assert result.text == ANSWER_TEXT
        assert create.await_count == 2

    async def test_auth_error_is_not_retried(self) -> None:
        create = AsyncMock(side_effect=_status_error(anthropic.AuthenticationError, 401))
        adapter = _make_adapter(create, max_retries=1)

        with pytest.raises(LLMAdapterError) as exc_info:
            await adapter.generate("system", "prompt", trace_id="trace-auth")

        assert exc_info.value.code == "AUTH_ERROR"
        assert exc_info.value.retryable is False
        assert create.await_count == 1

    async def test_bad_request_is_internal_error(self) -> None:
        create = AsyncMock(side_effect=_status_error(anthropic.BadRequestError, 400))
        adapter = _make_adapter(create)

        with pytest.raises(LLMAdapterError) as exc_info:
            await adapter.generate("system", "prompt", trace_id="trace-bad")

        assert exc_info.value.code == "INTERNAL_ERROR"
        assert create.await_count == 1
