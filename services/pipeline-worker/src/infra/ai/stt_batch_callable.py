"""Factory for a production STTCallable using Google Cloud Speech-to-Text v2 BatchRecognize."""

import asyncio
from time import perf_counter
from typing import Any

from google.api_core import exceptions as google_exceptions
from google.api_core import retry as google_retry
from google.api_core.client_options import ClientOptions
from google.rpc import code_pb2
from loguru import logger

from src.infra.ai.google_stt_adapter import (
    ExternalAIAdapterError,
    KeptRangeMs,
    STTCallable,
    TranscriptWordDTO,
    is_word_in_range,
    segments_from_words,
)
from src.infra.ai.word_offset_repairer import (
    UnrepairableWordOffsetsError,
    WordOffsetRepairer,
)

_FILE_ERROR_POLICY = {
    code_pb2.DEADLINE_EXCEEDED: ("TIMEOUT", True),
    code_pb2.RESOURCE_EXHAUSTED: ("RATE_LIMITED", True),
    code_pb2.UNAVAILABLE: ("UNAVAILABLE", True),
    code_pb2.INVALID_ARGUMENT: ("INVALID_REQUEST", False),
}

# 작업 상태 조회(GetOperation)만의 재시도 정책. 작업 완료를 기다리는 폴링 주기와는 별개다.
# 조회 호출 한 번이 일시 오류로 실패해도 이미 서버에서 진행 중인 STT 작업을 버리지 않게 한다.
_POLL_RETRY_INITIAL_SEC = 1.0
_POLL_RETRY_MAXIMUM_SEC = 10.0
_POLL_RETRY_MULTIPLIER = 2.0
_POLL_RETRY_TIMEOUT_SEC = 300.0


def build_poll_retry() -> google_retry.Retry:
    """Return the retry policy applied to each BatchRecognize status poll."""
    return google_retry.Retry(
        predicate=google_retry.if_exception_type(
            google_exceptions.ResourceExhausted,
            google_exceptions.ServiceUnavailable,
            google_exceptions.DeadlineExceeded,
        ),
        initial=_POLL_RETRY_INITIAL_SEC,
        maximum=_POLL_RETRY_MAXIMUM_SEC,
        multiplier=_POLL_RETRY_MULTIPLIER,
        timeout=_POLL_RETRY_TIMEOUT_SEC,
    )


# google stt: 초단위 -> biblio: 밀리초 단위 변환
def _duration_to_ms(duration: Any, trace_id: str) -> int:
    try:
        return int(duration.total_seconds() * 1000)
    except (AttributeError, TypeError, ValueError) as exc:
        raise _stt_parse_error("STT word time offsets missing", trace_id) from exc


def _word_text(word: Any) -> str:
    return str(getattr(word, "word", "")).strip()


def _stt_parse_error(message: str, trace_id: str) -> ExternalAIAdapterError:
    return ExternalAIAdapterError(
        code="INTERNAL_ERROR",
        message=message,
        trace_id=trace_id,
        provider="google-stt",
        retryable=False,
    )


def _raise_for_file_result_error(uri: str, file_result: Any, trace_id: str) -> None:
    error = getattr(file_result, "error", None)
    error_code = int(getattr(error, "code", code_pb2.OK))
    if error_code == code_pb2.OK:
        return

    #  Google 오류 코드를 Biblio 오류 코드와 재시도 여부로 변환
    app_code, retryable = _FILE_ERROR_POLICY.get(
        error_code,
        ("INTERNAL_ERROR", False),
    )
    del uri
    detail = f"STT BatchRecognize file failed error_code={error_code}"
    logger.bind(
        log_schema_version=2,
        event_name="stt.request.failed",
        trace_id=trace_id,
        provider="google-stt",
        provider_error_code=error_code,
    ).error("stt.request.failed")
    raise ExternalAIAdapterError(
        code=app_code,
        message=detail,
        trace_id=trace_id,
        provider="google-stt",
        retryable=retryable,
    )


def _normalize_word(word: Any, trace_id: str) -> TranscriptWordDTO:
    text = _word_text(word)
    if not text:
        raise _stt_parse_error("STT word text missing", trace_id)
    try:
        start_ms = _duration_to_ms(word.start_offset, trace_id)
        end_ms = _duration_to_ms(word.end_offset, trace_id)
    except AttributeError as exc:
        raise _stt_parse_error("STT word time offsets missing", trace_id) from exc
    return TranscriptWordDTO(text=text, start_ms=start_ms, end_ms=end_ms)


def _repair_file_words(
    words: list[TranscriptWordDTO],
    trace_id: str,
    kept_range_ms: KeptRangeMs | None,
) -> list[TranscriptWordDTO]:
    """Repair word offsets; if that fails, retry with only the words this part keeps.

    Words in the overlap that the neighboring part owns are dropped at merge time anyway,
    so a broken offset there must not fail the whole part.
    """
    try:
        return WordOffsetRepairer(trace_id).repair(words)
    except UnrepairableWordOffsetsError as exc:
        full_repair_error = exc
    kept_words = (
        [word for word in words if is_word_in_range(word, kept_range_ms)]
        if kept_range_ms is not None
        else words
    )
    if len(kept_words) == len(words):
        raise _stt_parse_error(
            "STT word time offsets are invalid", trace_id
        ) from full_repair_error
    _log_words_outside_kept_range(trace_id, kept_range_ms, len(words) - len(kept_words))
    try:
        return WordOffsetRepairer(trace_id).repair(kept_words)
    except UnrepairableWordOffsetsError as exc:
        raise _stt_parse_error("STT word time offsets are invalid", trace_id) from exc


def _log_words_outside_kept_range(
    trace_id: str,
    kept_range_ms: KeptRangeMs | None,
    dropped_word_count: int,
) -> None:
    logger.bind(
        log_schema_version=2,
        event_name="stt.word_offsets.outside_kept_range_dropped",
        trace_id=trace_id,
        kept_range_ms=kept_range_ms,
        dropped_word_count=dropped_word_count,
    ).warning("stt.word_offsets.outside_kept_range_dropped")


def _parse_batch_recognize_response(
    response: Any,
    stt_model_version: str,
    trace_id: str = "",
    kept_range_ms: KeptRangeMs | None = None,
) -> dict:
    normalized_words: list[TranscriptWordDTO] = []
    for uri, file_result in response.results.items():
        _raise_for_file_result_error(uri, file_result, trace_id)
        transcript = getattr(getattr(file_result, "inline_result", None), "transcript", None)
        if transcript is None:
            transcript = getattr(file_result, "transcript", None)
        if transcript is None:
            continue
        file_words: list[TranscriptWordDTO] = []
        for result in transcript.results:
            if not result.alternatives:
                continue
            alt = result.alternatives[0]
            text = alt.transcript.strip()
            words = list(getattr(alt, "words", []) or [])
            if text and not words:
                raise _stt_parse_error("STT word time offsets missing", trace_id)
            file_words.extend(_normalize_word(word, trace_id) for word in words)
        normalized_words.extend(_repair_file_words(file_words, trace_id, kept_range_ms))
    normalized_words.sort(key=lambda word: word.start_ms)
    segments = segments_from_words(normalized_words)
    return {
        "segments": [
            {"text": segment.text, "start_ms": segment.start_ms, "end_ms": segment.end_ms}
            for segment in segments
        ],
        "words": [
            {"text": word.text, "start_ms": word.start_ms, "end_ms": word.end_ms}
            for word in normalized_words
        ],
        "stt_model_version": stt_model_version,
    }


def build_stt_callable(
    *,
    project_id: str,
    location: str,
    recognizer: str,
    model: str,
    submit_timeout_sec: int,
    operation_timeout_sec: int,
) -> STTCallable:
    """Return an async callable(audio_uri, trace_id) -> dict compatible with STTCallable.

    Uses google.cloud.speech_v2 BatchRecognize with inline response.
    The actual SDK call is blocking, so it runs in asyncio.to_thread.
    """
    from google.cloud.speech_v2 import SpeechClient
    from google.cloud.speech_v2.types import cloud_speech

    recognizer_name = recognizer or f"projects/{project_id}/locations/{location}/recognizers/_"

    client = SpeechClient(client_options=ClientOptions(
        api_endpoint=f"{location}-speech.googleapis.com"
    ))
    poll_retry = build_poll_retry()

    def _map_google_error(exc: Exception, *, trace_id: str, stage: str) -> ExternalAIAdapterError:
        if isinstance(exc, google_exceptions.DeadlineExceeded):
            return ExternalAIAdapterError(
                code="TIMEOUT",
                message=f"STT {stage} timed out",
                trace_id=trace_id,
                provider="google-stt",
                retryable=True,
            )
        if isinstance(exc, google_exceptions.ServiceUnavailable):
            return ExternalAIAdapterError(
                code="UNAVAILABLE",
                message=f"STT {stage} unavailable",
                trace_id=trace_id,
                provider="google-stt",
                retryable=True,
            )
        if isinstance(exc, google_exceptions.ResourceExhausted):
            return ExternalAIAdapterError(
                code="RATE_LIMITED",
                message=f"STT {stage} rate limited",
                trace_id=trace_id,
                provider="google-stt",
                retryable=True,
            )
        if isinstance(exc, google_exceptions.InvalidArgument):
            return ExternalAIAdapterError(
                code="INVALID_REQUEST",
                message=f"STT {stage} invalid request",
                trace_id=trace_id,
                provider="google-stt",
                retryable=False,
            )
        return ExternalAIAdapterError(
            code="INTERNAL_ERROR",
            message=f"STT {stage} failed: {exc}",
            trace_id=trace_id,
            provider="google-stt",
            retryable=False,
        )

    def _sync_batch_recognize(audio_uri: str, trace_id: str) -> dict:
        config = cloud_speech.RecognitionConfig(
            auto_decoding_config=cloud_speech.AutoDetectDecodingConfig(),
            language_codes=["ko-KR"],
            model=model,
            features=cloud_speech.RecognitionFeatures(
                enable_word_time_offsets=True,
            ),
        )
        file_metadata = cloud_speech.BatchRecognizeFileMetadata(uri=audio_uri)
        request = cloud_speech.BatchRecognizeRequest(
            recognizer=recognizer_name,
            config=config,
            files=[file_metadata],
            recognition_output_config=cloud_speech.RecognitionOutputConfig(
                inline_response_config=cloud_speech.InlineOutputConfig(),
            ),
        )
        try:
            operation = client.batch_recognize(request=request, timeout=submit_timeout_sec)
        except Exception as exc:
            raise _map_google_error(exc, trace_id=trace_id, stage="submit") from exc

        try:
            return operation.result(timeout=operation_timeout_sec, retry=poll_retry)
        except Exception as exc:
            raise _map_google_error(exc, trace_id=trace_id, stage="operation") from exc

    async def stt_callable(
        audio_uri: str,
        trace_id: str,
        kept_range_ms: KeptRangeMs | None = None,
    ) -> dict:
        started_at = perf_counter()
        logger.bind(
            log_schema_version=2,
            event_name="stt.request.started",
            trace_id=trace_id,
            provider="google-stt",
        ).info("stt.request.started")
        try:
            response = await asyncio.to_thread(_sync_batch_recognize, audio_uri, trace_id)
        except Exception as exc:
            duration_ms = (perf_counter() - started_at) * 1000
            logger.bind(
                log_schema_version=2,
                event_name="stt.request.failed",
                trace_id=trace_id,
                provider="google-stt",
                duration_ms=duration_ms,
                failure_code=type(exc).__name__,
            ).error("stt.request.failed")
            raise
        result = _parse_batch_recognize_response(
            response,
            model,
            trace_id=trace_id,
            kept_range_ms=kept_range_ms,
        )
        duration_ms = (perf_counter() - started_at) * 1000
        logger.bind(
            log_schema_version=2,
            event_name="stt.request.succeeded",
            trace_id=trace_id,
            provider="google-stt",
            duration_ms=duration_ms,
            segment_count=len(result["segments"]),
            word_count=len(result.get("words") or []),
        ).info("stt.request.succeeded")
        return result

    return stt_callable
