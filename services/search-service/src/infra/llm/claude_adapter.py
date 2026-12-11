"""Claude LLM adapter for Search Service.

Uses the Anthropic Python SDK (async client).
Auth: explicit API key when given, otherwise the SDK default resolution
(ANTHROPIC_API_KEY env var or an `ant auth login` profile).
Retry policy: timeout/connection/429/5xx up to LLM_MAX_RETRIES with 200ms
exponential backoff, aligned with GeminiLLMAdapter. SDK built-in retries are off.
Sampling parameters (temperature) are not sent: current Claude models reject them.
"""

import anthropic

from src.common.logging import warning as log_warning
from src.common.retry import RetryableError, retry_with_backoff
from src.infra.llm.base import LLMAdapter, LLMAdapterError, LLMGenerationResult

_REFUSAL_STOP_REASON = "refusal"
_MAX_TOKENS_STOP_REASON = "max_tokens"


class ClaudeLLMAdapter(LLMAdapter):
    def __init__(
        self,
        *,
        model_name: str,
        api_key: str | None = None,
        timeout_sec: int = 3,
        max_retries: int = 1,
        max_output_tokens: int = 512,
        effort: str = "low",
    ) -> None:
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            timeout=float(timeout_sec),
            max_retries=0,
        )
        self._model_name = model_name
        self._max_retries = max_retries
        self._max_output_tokens = max_output_tokens
        self._effort = effort

    async def generate(
        self, system_prompt: str, user_prompt: str, *, trace_id: str
    ) -> LLMGenerationResult:
        async def _attempt() -> LLMGenerationResult:
            return await self._generate_once(system_prompt, user_prompt, trace_id)

        return await retry_with_backoff(_attempt, max_retries=self._max_retries)

    async def _generate_once(
        self, system_prompt: str, user_prompt: str, trace_id: str
    ) -> LLMGenerationResult:
        try:
            response = await self._call_claude(system_prompt, user_prompt)
        except anthropic.APIError as exc:
            raise self._translate_error(exc) from exc
        self._raise_if_refused(response, trace_id)
        text = self._extract_text(response, trace_id)
        self._log_if_truncated(response, trace_id, text)
        return LLMGenerationResult(
            text=text,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )

    async def _call_claude(self, system_prompt: str, user_prompt: str):
        return await self._client.messages.create(
            model=self._model_name,
            max_tokens=self._max_output_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            output_config={"effort": self._effort},
        )

    def _raise_if_refused(self, response, trace_id: str) -> None:
        if response.stop_reason != _REFUSAL_STOP_REASON:
            return
        stop_details = getattr(response, "stop_details", None)
        log_warning(
            "claude.refusal",
            trace_id=trace_id,
            model_name=self._model_name,
            category=getattr(stop_details, "category", None),
        )
        raise LLMAdapterError(
            code="REFUSED",
            message="Claude declined the request.",
            retryable=False,
        )

    def _extract_text(self, response, trace_id: str) -> str:
        text = "".join(
            block.text for block in response.content if block.type == "text"
        ).strip()
        if not text:
            log_warning(
                "claude.empty_response",
                trace_id=trace_id,
                model_name=self._model_name,
                stop_reason=response.stop_reason,
            )
            raise LLMAdapterError(
                code="INTERNAL_ERROR",
                message="Claude returned an empty response.",
                retryable=False,
            )
        return text

    def _log_if_truncated(self, response, trace_id: str, text: str) -> None:
        if response.stop_reason != _MAX_TOKENS_STOP_REASON:
            return
        log_warning(
            "claude.max_tokens_reached",
            trace_id=trace_id,
            model_name=self._model_name,
            max_output_tokens=self._max_output_tokens,
            output_tokens=response.usage.output_tokens,
            response_chars=len(text),
        )

    def _translate_error(self, exc: anthropic.APIError) -> Exception:
        if isinstance(exc, anthropic.APITimeoutError):
            return self._retryable("TIMEOUT", f"Claude timed out: {exc}")
        if isinstance(exc, anthropic.APIConnectionError):
            return self._retryable("UNAVAILABLE", f"Claude connection failed: {exc}")
        if isinstance(exc, anthropic.RateLimitError):
            return self._retryable("RATE_LIMITED", "Claude rate limited (429)")
        if isinstance(exc, anthropic.InternalServerError):
            return self._retryable("UNAVAILABLE", f"Claude service unavailable ({exc.status_code})")
        if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            return LLMAdapterError(
                code="AUTH_ERROR",
                message="Claude authentication failed",
                retryable=False,
            )
        return LLMAdapterError(
            code="INTERNAL_ERROR",
            message=f"Claude API error: {exc}",
            retryable=False,
        )

    @staticmethod
    def _retryable(code: str, message: str) -> RetryableError:
        return RetryableError(LLMAdapterError(code=code, message=message, retryable=True))

    async def aclose(self) -> None:
        await self._client.close()
