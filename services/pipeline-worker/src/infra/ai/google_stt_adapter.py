import asyncio
import random
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from loguru import logger

from src.infra.ai.retry_policy import (
    JitterCallable,
    SleepCallable,
    exponential_backoff_with_jitter,
)


MAX_WORDS_PER_SEGMENT = 100
SENTENCE_ENDING_MARKS = (".", "!", "?")


@dataclass(slots=True)
class TranscriptSegmentDTO:
    text: str
    start_ms: int
    end_ms: int


@dataclass(slots=True)
class TranscriptWordDTO:
    text: str
    start_ms: int
    end_ms: int


@dataclass(slots=True)
class STTTranscriptionResult:
    segments: list[TranscriptSegmentDTO]
    stt_model_version: str
    words: list[TranscriptWordDTO] | None = None


@dataclass(slots=True)
class SegmentDrainResult:
    segments: list[TranscriptSegmentDTO]
    pending_words: list[TranscriptWordDTO]


@dataclass(slots=True)
class ExternalAIAdapterError(Exception):
    code: str
    message: str
    trace_id: str
    provider: str
    retryable: bool
    attempt_count: int = 1

    def __str__(self) -> str:
        return f"{self.provider}:{self.code}:{self.message}"


# (audio_uri, trace_id) 위치 인자 두 개를 받는다. 조각이 실제로 맡는 구간이 있으면
# kept_range_ms 키워드 인자(조각 기준 시작·끝 ms)를 추가로 받는다.
STTCallable = Callable[..., Awaitable[dict[str, Any] | STTTranscriptionResult]]

# 조각이 맡는 구간. 조각 기준 ms이며 시작은 포함, 끝은 제외한다.
KeptRangeMs = tuple[float, float]


@dataclass(slots=True)
class STTOperationCheckpoint:
    name: str | None
    save: Callable[[str | None, str | None], Awaitable[None]]

    async def update(self, name: str | None) -> None:
        await self.save(self.name, name)
        self.name = name


def is_word_in_range(word: TranscriptWordDTO, kept_range_ms: KeptRangeMs) -> bool:
    """Return True when the word midpoint falls in [start, end) of the range.

    Shared by part merging and STT repair fallback so both use one ownership rule.
    """
    lower_ms, upper_ms = kept_range_ms
    midpoint = (word.start_ms + word.end_ms) / 2
    return lower_ms <= midpoint < upper_ms


def segments_from_words(words: list[TranscriptWordDTO]) -> list[TranscriptSegmentDTO]:
    return drain_segments(words, flush=True).segments


def drain_segments(
    words: list[TranscriptWordDTO],
    *,
    pending_words: list[TranscriptWordDTO] | None = None,
    flush: bool = False,
) -> SegmentDrainResult:
    segments: list[TranscriptSegmentDTO] = []
    buffered_words = list(pending_words or ())
    for word in words:
        if not word.text:
            continue
        buffered_words.append(word)
        if word.text.endswith(SENTENCE_ENDING_MARKS) or len(buffered_words) >= MAX_WORDS_PER_SEGMENT:
            segments.append(_segment_from_words(buffered_words))
            buffered_words = []
    if flush and buffered_words:
        segments.append(_segment_from_words(buffered_words))
        buffered_words = []
    return SegmentDrainResult(segments=segments, pending_words=buffered_words)


def _segment_from_words(words: list[TranscriptWordDTO]) -> TranscriptSegmentDTO:
    return TranscriptSegmentDTO(
        text=" ".join(word.text for word in words),
        start_ms=words[0].start_ms,
        end_ms=words[-1].end_ms,
    )


class GoogleSTTAdapter:
    def __init__(
        self,
        client: STTCallable,
        *,
        max_retries: int,
        sleep: SleepCallable = asyncio.sleep,
        jitter: JitterCallable = random.random,
    ) -> None:
        self._client = client
        self._max_retries = max_retries
        self._sleep = sleep
        self._jitter = jitter

    async def transcribe(
        self,
        *,
        audio_uri: str,
        trace_id: str,
        kept_range_ms: KeptRangeMs | None = None,
        checkpoint: STTOperationCheckpoint | None = None,
    ) -> STTTranscriptionResult:
        if not audio_uri.startswith("gs://"):
            raise ExternalAIAdapterError(
                code="INVALID_REQUEST",
                message="audio_uri must use the gs:// scheme",
                trace_id=trace_id,
                provider="google-stt",
                retryable=False,
            )

        last_error: ExternalAIAdapterError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._call_client(audio_uri, trace_id, kept_range_ms, checkpoint)
                return self._normalize(response, trace_id)
            except (asyncio.TimeoutError, TimeoutError):
                last_error = ExternalAIAdapterError(
                    code="TIMEOUT",
                    message="STT request timed out",
                    trace_id=trace_id,
                    provider="google-stt",
                    retryable=True,
                )
            except ExternalAIAdapterError as exc:
                last_error = exc
                if not exc.retryable:
                    raise
            assert last_error is not None
            last_error.attempt_count = attempt + 1
            if attempt >= self._max_retries:
                raise last_error
            delay_seconds = exponential_backoff_with_jitter(attempt, self._jitter())
            logger.bind(
                log_schema_version=2,
                event_name="stt.request.retry",
                trace_id=trace_id,
                provider="google-stt",
                provider_attempt=attempt + 1,
                failure_code=last_error.code,
                retryable=True,
                retry_delay_ms=round(delay_seconds * 1000),
            ).warning("stt.request.retry")
            await self._sleep(delay_seconds)

        assert last_error is not None
        raise last_error

    async def _call_client(
        self,
        audio_uri: str,
        trace_id: str,
        kept_range_ms: KeptRangeMs | None,
        checkpoint: STTOperationCheckpoint | None,
    ) -> dict[str, Any] | STTTranscriptionResult:
        options: dict[str, Any] = {}
        if kept_range_ms is not None:
            options["kept_range_ms"] = kept_range_ms
        if checkpoint is not None:
            options["checkpoint"] = checkpoint
        return await self._client(audio_uri, trace_id, **options)

    def _normalize(self, response: dict[str, Any] | STTTranscriptionResult, trace_id: str) -> STTTranscriptionResult:
        if isinstance(response, STTTranscriptionResult):
            return response

        model_version = response.get("stt_model_version")
        segments = response.get("segments", [])
        if not model_version:
            raise ExternalAIAdapterError(
                code="INTERNAL_ERROR",
                message="STT model version missing",
                trace_id=trace_id,
                provider="google-stt",
                retryable=False,
            )
        raw_words = response.get("words") if "words" in response else None
        normalized_words = [
            TranscriptWordDTO(
                text=str(word["text"]),
                start_ms=int(word["start_ms"]),
                end_ms=int(word["end_ms"]),
            )
            for word in sorted(raw_words or [], key=lambda item: int(item["start_ms"]))
        ]
        normalized_segments = [
            TranscriptSegmentDTO(
                text=segment["text"],
                start_ms=int(segment["start_ms"]),
                end_ms=int(segment["end_ms"]),
            )
            for segment in sorted(segments, key=lambda item: int(item["start_ms"]))
        ]
        return STTTranscriptionResult(
            segments=normalized_segments,
            stt_model_version=str(model_version),
            words=normalized_words if raw_words is not None else None,
        )
