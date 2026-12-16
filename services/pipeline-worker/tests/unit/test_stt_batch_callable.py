import asyncio
from types import SimpleNamespace

import google.cloud.speech_v2 as speech_v2
import pytest
from google.api_core import exceptions as google_exceptions
from google.api_core import operation_async
from google.longrunning import operations_pb2
from google.rpc import code_pb2
from loguru import logger

from src.infra.ai.google_stt_adapter import ExternalAIAdapterError, STTOperationCheckpoint
from src.infra.ai.stt_batch_callable import (
    _parse_batch_recognize_response,
    build_poll_retry,
    build_stt_callable,
)


def _duration(seconds: float) -> SimpleNamespace:
    return SimpleNamespace(total_seconds=lambda: seconds)


def _word(text: str, start_seconds: float, end_seconds: float) -> SimpleNamespace:
    return SimpleNamespace(
        word=text,
        start_offset=_duration(start_seconds),
        end_offset=_duration(end_seconds),
    )


def _word_without_end_offset(text: str, start_seconds: float) -> SimpleNamespace:
    return SimpleNamespace(
        word=text,
        start_offset=_duration(start_seconds),
    )


def _word_with_invalid_start_offset(text: str, end_seconds: float) -> SimpleNamespace:
    return SimpleNamespace(
        word=text,
        start_offset=SimpleNamespace(total_seconds=lambda: None),
        end_offset=_duration(end_seconds),
    )


def _result(text: str, end_seconds: float, start_seconds: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(
        alternatives=[SimpleNamespace(transcript=text, words=[_word(text, start_seconds, end_seconds)])],
    )


def _result_with_words(text: str, words: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(
        alternatives=[SimpleNamespace(transcript=text, words=words)],
    )


def _response_with_words(text: str, words: list[SimpleNamespace]) -> SimpleNamespace:
    result = _result_with_words(text, words)
    return SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(transcript=SimpleNamespace(results=[result]))
            )
        }
    )


def test_parse_batch_recognize_response_reads_inline_result_transcript() -> None:
    inline_transcript = SimpleNamespace(results=[_result("hello world", 1.25, 0.1)])
    file_result = SimpleNamespace(
        inline_result=SimpleNamespace(transcript=inline_transcript),
        transcript=SimpleNamespace(results=[]),
    )
    response = SimpleNamespace(results={"gs://bucket/audio.flac": file_result})

    parsed = _parse_batch_recognize_response(response, "chirp_2")

    assert parsed["stt_model_version"] == "chirp_2"
    assert parsed["segments"] == [
        {"text": "hello world", "start_ms": 100, "end_ms": 1250},
    ]


def test_parse_batch_recognize_response_redacts_file_uri_and_provider_message() -> None:
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                error=SimpleNamespace(
                    code=code_pb2.INVALID_ARGUMENT,
                    message="Audio duration exceeds the allowed limit",
                )
            )
        }
    )

    with pytest.raises(ExternalAIAdapterError) as error_info:
        _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-file-error")

    error = error_info.value
    assert error.code == "INVALID_REQUEST"
    assert error.message == "STT BatchRecognize file failed error_code=3"
    assert "gs://" not in error.message
    assert "Audio duration" not in error.message
    assert error.trace_id == "trace-file-error"
    assert error.provider == "google-stt"
    assert error.retryable is False


@pytest.mark.parametrize(
    ("provider_code", "expected_code"),
    [
        (code_pb2.DEADLINE_EXCEEDED, "TIMEOUT"),
        (code_pb2.RESOURCE_EXHAUSTED, "RATE_LIMITED"),
        (code_pb2.UNAVAILABLE, "UNAVAILABLE"),
    ],
)
def test_parse_batch_recognize_response_keeps_retryable_file_error_policy(
    provider_code: int,
    expected_code: str,
) -> None:
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                error=SimpleNamespace(code=provider_code, message="Temporary provider error")
            )
        }
    )

    with pytest.raises(ExternalAIAdapterError) as error_info:
        _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-retryable-error")

    error = error_info.value
    assert error.code == expected_code
    assert error.retryable is True


def test_parse_batch_recognize_response_uses_word_offsets_for_segment_timestamps() -> None:
    words = [
        _word("Hello", 0.1, 0.4),
        _word("world.", 0.5, 1.25),
        _word("Again.", 1.5, 2.0),
    ]
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(
                    transcript=SimpleNamespace(results=[_result_with_words("Hello world. Again.", words)])
                )
            )
        }
    )

    parsed = _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-1")

    assert parsed["segments"] == [
        {"text": "Hello world.", "start_ms": 100, "end_ms": 1250},
        {"text": "Again.", "start_ms": 1500, "end_ms": 2000},
    ]
    assert parsed["words"] == [
        {"text": "Hello", "start_ms": 100, "end_ms": 400},
        {"text": "world.", "start_ms": 500, "end_ms": 1250},
        {"text": "Again.", "start_ms": 1500, "end_ms": 2000},
    ]


def test_parse_batch_recognize_response_splits_segment_after_one_hundred_words_without_punctuation() -> None:
    words = [_word(f"word{i}", i * 0.1, (i * 0.1) + 0.05) for i in range(101)]
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(
                    transcript=SimpleNamespace(
                        results=[_result_with_words(" ".join(word.word for word in words), words)]
                    )
                )
            )
        }
    )

    parsed = _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-2")

    assert len(parsed["segments"]) == 2
    assert parsed["segments"][0]["text"] == " ".join(f"word{i}" for i in range(100))
    assert parsed["segments"][0]["start_ms"] == 0
    assert parsed["segments"][0]["end_ms"] == 9950
    assert parsed["segments"][1] == {"text": "word100", "start_ms": 10000, "end_ms": 10050}


def test_parse_batch_recognize_response_returns_empty_segments_for_silence() -> None:
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(transcript=SimpleNamespace(results=[SimpleNamespace(alternatives=[])]))
            )
        }
    )

    parsed = _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-3")

    assert parsed["segments"] == []


def test_parse_batch_recognize_response_fails_when_transcript_has_no_word_offsets() -> None:
    result = SimpleNamespace(
        alternatives=[SimpleNamespace(transcript="Hello world.", words=[])],
    )
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(transcript=SimpleNamespace(results=[result]))
            )
        }
    )

    with pytest.raises(ExternalAIAdapterError, match="word time offsets missing"):
        _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-4")


def test_parse_batch_recognize_response_fails_when_word_end_offset_is_missing() -> None:
    result = _result_with_words("Hello.", [_word_without_end_offset("Hello.", 0.1)])
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(transcript=SimpleNamespace(results=[result]))
            )
        }
    )

    with pytest.raises(ExternalAIAdapterError, match="word time offsets missing"):
        _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-5")


class TestReversedWordOffsetRepair:
    def test_repairs_corrupted_shared_boundary_between_adjacent_words(self) -> None:
        words = [
            _word("rebuild.", 390.600, 391.160),
            _word("Doesn'", 391.160, 63.640),
            _word("really", 63.640, 391.520),
            _word("matter", 391.520, 392.040),
            _word("whether", 392.080, 392.320),
        ]

        parsed = _parse_batch_recognize_response(
            _response_with_words("rebuild. Doesn' really matter whether", words),
            "chirp_3",
            trace_id="trace-repair-shared-boundary",
        )

        assert parsed["words"][1:3] == [
            {"text": "Doesn'", "start_ms": 391160, "end_ms": 391340},
            {"text": "really", "start_ms": 391340, "end_ms": 391520},
        ]

    def test_repairs_invalid_start_from_previous_word_end(self) -> None:
        words = [
            _word("보시면", 247.640, 248.120),
            _word("13으로부터", 249.160, 248.360),
            _word("왼쪽", 248.360, 251.240),
        ]
        records: list[dict] = []
        sink_id = logger.add(
            lambda message: records.append(message.record),
            level="WARNING",
        )
        try:
            parsed = _parse_batch_recognize_response(
                _response_with_words("보시면 13으로부터 왼쪽", words),
                "chirp_3",
                trace_id="trace-repair-start",
            )
        finally:
            logger.remove(sink_id)

        assert parsed["words"][1] == {
            "text": "13으로부터",
            "start_ms": 248120,
            "end_ms": 248360,
        }
        repair_record = next(
            record
            for record in records
            if record["extra"].get("event_name") == "stt.word_offsets.corrected"
        )
        assert repair_record["extra"]["word_index"] == 1
        assert repair_record["extra"]["raw_start_ms"] == 249160
        assert repair_record["extra"]["corrected_start_ms"] == 248120
        assert "word" not in repair_record["extra"]
        assert "stt_uri" not in repair_record["extra"]

    def test_repairs_invalid_end_from_next_word_start(self) -> None:
        words = [
            _word("a", 1.0, 3.0),
            _word("b", 6.0, 2.0),
            _word("c", 7.0, 9.0),
        ]

        parsed = _parse_batch_recognize_response(
            _response_with_words("a b c", words),
            "chirp_3",
            trace_id="trace-repair-end",
        )

        assert parsed["words"][1] == {"text": "b", "start_ms": 6000, "end_ms": 7000}

    def test_uses_both_neighbor_boundaries_when_reversed_offsets_are_in_bounds(self) -> None:
        words = [
            _word("a", 1.0, 3.0),
            _word("b", 6.0, 4.0),
            _word("c", 7.0, 9.0),
        ]

        parsed = _parse_batch_recognize_response(
            _response_with_words("a b c", words),
            "chirp_3",
            trace_id="trace-repair-both",
        )

        assert parsed["words"][1] == {"text": "b", "start_ms": 3000, "end_ms": 7000}

    def test_repairs_multiple_isolated_words(self) -> None:
        words = [
            _word("a", 0.0, 1.0),
            _word("b", 3.0, 0.5),
            _word("c", 4.0, 5.0),
            _word("d", 7.0, 4.5),
            _word("e", 8.0, 9.0),
        ]

        parsed = _parse_batch_recognize_response(
            _response_with_words("a b c d e", words),
            "chirp_3",
            trace_id="trace-repair-multiple",
        )

        assert parsed["words"][1] == {"text": "b", "start_ms": 3000, "end_ms": 4000}
        assert parsed["words"][3] == {"text": "d", "start_ms": 7000, "end_ms": 8000}

    @pytest.mark.parametrize(
        "words",
        [
            [_word("only", 2.0, 1.0)],
            [
                _word("a", 0.0, 1.0),
                _word("b", 3.0, 0.5),
                _word("c", 4.0, 2.0),
                _word("d", 5.0, 6.0),
            ],
            [
                _word("a", 0.0, 5.0),
                _word("b", 6.0, 2.0),
                _word("c", 4.0, 7.0),
            ],
        ],
        ids=["missing-neighbors", "consecutive-reversals", "overlapping-neighbor-bounds"],
    )
    def test_fails_when_reversed_offsets_cannot_be_repaired(
        self,
        words: list[SimpleNamespace],
    ) -> None:
        with pytest.raises(ExternalAIAdapterError, match="word time offsets are invalid"):
            _parse_batch_recognize_response(
                _response_with_words("invalid words", words),
                "chirp_3",
                trace_id="trace-unrepairable",
            )

    @pytest.mark.parametrize(
        "words",
        [
            [
                _word("rebuild.", 390.600, 391.160),
                _word("Doesn'", 391.160, 63.640),
                _word("really", 63.660, 391.520),
                _word("matter", 391.520, 392.040),
            ],
            [
                _word("rebuild.", 390.600, 391.160),
                _word("Doesn'", 391.160, 63.640),
                _word("really", 63.640, 392.500),
                _word("matter", 392.040, 392.600),
            ],
            [
                _word("rebuild.", 390.600, 391.160),
                _word("Doesn'", 391.160, 63.640),
                _word("really", 63.640, 391.520),
            ],
        ],
        ids=["different-boundaries", "unordered-following-boundary", "missing-following-word"],
    )
    def test_does_not_repair_unsafe_shared_boundary(
        self,
        words: list[SimpleNamespace],
    ) -> None:
        with pytest.raises(ExternalAIAdapterError, match="word time offsets are invalid"):
            _parse_batch_recognize_response(
                _response_with_words("unsafe shared boundary", words),
                "chirp_3",
                trace_id="trace-unsafe-shared-boundary",
            )


class TestKeptRangeFallback:
    def _words(self) -> list[SimpleNamespace]:
        return [
            _word("a", 0.0, 5.0),
            _word("b", 6.0, 2.0),
            _word("c", 4.0, 7.0),
        ]

    def test_drops_unrepairable_words_owned_by_the_neighbor_part(self) -> None:
        parsed = _parse_batch_recognize_response(
            _response_with_words("tail error", self._words()),
            "chirp_3",
            trace_id="trace-kept-range",
            kept_range_ms=(0, 3_000),
        )

        assert parsed["words"] == [{"text": "a", "start_ms": 0, "end_ms": 5000}]

    def test_still_fails_when_unrepairable_words_are_inside_kept_range(self) -> None:
        with pytest.raises(ExternalAIAdapterError, match="word time offsets are invalid"):
            _parse_batch_recognize_response(
                _response_with_words("inner error", self._words()),
                "chirp_3",
                trace_id="trace-kept-range-inner",
                kept_range_ms=(0, 10_000),
            )

    def test_keeps_all_words_when_repair_succeeds(self) -> None:
        words = [_word("a", 0.0, 1.0), _word("b", 9.0, 9.5)]

        parsed = _parse_batch_recognize_response(
            _response_with_words("clean", words),
            "chirp_3",
            trace_id="trace-kept-range-clean",
            kept_range_ms=(0, 3_000),
        )

        assert [word["text"] for word in parsed["words"]] == ["a", "b"]


def test_parse_batch_recognize_response_wraps_invalid_duration_values() -> None:
    result = _result_with_words("Hello.", [_word_with_invalid_start_offset("Hello.", 1.0)])
    response = SimpleNamespace(
        results={
            "gs://bucket/audio.flac": SimpleNamespace(
                inline_result=SimpleNamespace(transcript=SimpleNamespace(results=[result]))
            )
        }
    )

    with pytest.raises(ExternalAIAdapterError, match="word time offsets missing"):
        _parse_batch_recognize_response(response, "chirp_3", trace_id="trace-7")


class _FlakyOperation:
    """operation.result()에 넘어온 retry로 조회 실패를 복구하는지 확인하는 테스트 대역."""

    def __init__(self, poll_errors: list[Exception], response: SimpleNamespace) -> None:
        self._poll_errors = list(poll_errors)
        self._response = response
        self.poll_count = 0
        self.operation = SimpleNamespace(name="projects/test/locations/us/operations/1", done=False)

    async def _poll(self) -> SimpleNamespace:
        self.poll_count += 1
        if self._poll_errors:
            raise self._poll_errors.pop(0)
        return self._response

    async def done(self, *, retry) -> bool:
        await retry(self._poll)()
        self.operation.done = True
        return True

    async def result(self) -> SimpleNamespace:
        return self._response


def _empty_response() -> SimpleNamespace:
    return SimpleNamespace(results={})


def _install_fake_speech_client(monkeypatch: pytest.MonkeyPatch, operation: _FlakyOperation) -> None:
    class _FakeSpeechClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def batch_recognize(self, request=None, timeout=None, retry=None) -> _FlakyOperation:  # noqa: ARG002
            return operation

    monkeypatch.setattr(speech_v2, "SpeechAsyncClient", _FakeSpeechClient)


def _run_stt_callable(operation_timeout_sec: float = 900) -> None:
    stt_callable = build_stt_callable(
        project_id="test-project",
        location="us",
        recognizer="",
        model="chirp_3",
        submit_timeout_sec=30,
        operation_timeout_sec=operation_timeout_sec,
    )
    asyncio.run(stt_callable("gs://bucket/audio.flac", "trace-poll"))


class TestOperationPollRetry:
    """조회 RPC가 일시 오류로 실패해도 진행 중인 STT 작업을 버리지 않는지 확인한다."""

    @pytest.mark.asyncio
    async def test_retries_resource_exhausted(self) -> None:
        retry = build_poll_retry()
        attempts: list[int] = []

        async def flaky_poll() -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise google_exceptions.ResourceExhausted("429 Resource has been exhausted")
            return "done"

        assert await retry(flaky_poll)() == "done"
        assert len(attempts) == 2

    @pytest.mark.parametrize(
        "error",
        [
            google_exceptions.ServiceUnavailable("503"),
            google_exceptions.DeadlineExceeded("504"),
        ],
    )
    @pytest.mark.asyncio
    async def test_retries_other_transient_errors(self, error: Exception) -> None:
        retry = build_poll_retry()
        attempts: list[int] = []

        async def flaky_poll() -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise error
            return "done"

        assert await retry(flaky_poll)() == "done"
        assert len(attempts) == 2

    @pytest.mark.asyncio
    async def test_does_not_retry_invalid_argument(self) -> None:
        retry = build_poll_retry()
        attempts: list[int] = []

        async def always_invalid() -> str:
            attempts.append(1)
            raise google_exceptions.InvalidArgument("bad request")

        with pytest.raises(google_exceptions.InvalidArgument):
            await retry(always_invalid)()
        assert len(attempts) == 1

    def test_stt_callable_survives_rate_limited_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        operation = _FlakyOperation(
            [google_exceptions.ResourceExhausted("429 Resource has been exhausted")],
            _empty_response(),
        )
        _install_fake_speech_client(monkeypatch, operation)

        _run_stt_callable()

        assert operation.poll_count == 2

    def test_stt_callable_bounds_operation_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class PendingOperation(_FlakyOperation):
            async def done(self, *, retry) -> bool:
                await asyncio.Event().wait()
                return False

        _install_fake_speech_client(monkeypatch, PendingOperation([], _empty_response()))

        with pytest.raises(ExternalAIAdapterError, match="operation timed out"):
            _run_stt_callable(operation_timeout_sec=0.01)


@pytest.mark.asyncio
async def test_cancelling_local_poll_resumes_checkpoint_without_resubmitting(monkeypatch):
    operation_name = "projects/test/locations/us/operations/accepted"
    polling = asyncio.Event()
    remote_done = asyncio.Event()
    names = []
    submissions = []

    class FakeSpeechClient:
        def __init__(self, **kwargs):
            self.transport = SimpleNamespace(operations_client=self)

        async def batch_recognize(self, *, request, timeout, retry):
            assert retry is None
            submissions.append(request)
            return operation_async.from_gapic(
                operations_pb2.Operation(name=operation_name),
                self,
                speech_v2.BatchRecognizeResponse,
            )

        async def get_operation(self, name, *, metadata, retry):
            assert names == [operation_name]
            assert name == operation_name
            polling.set()
            await remote_done.wait()
            operation = operations_pb2.Operation(name=name, done=True)
            operation.response.Pack(speech_v2.BatchRecognizeResponse.pb(speech_v2.BatchRecognizeResponse()))
            return operation

        async def cancel_operation(self, *_args, **_kwargs):
            pytest.fail("Cancelling a local poll must leave the remote operation running")

    async def save(expected, name):
        assert expected is None
        names.append(name)
        await asyncio.sleep(0)

    monkeypatch.setattr(speech_v2, "SpeechAsyncClient", FakeSpeechClient)
    recognize = build_stt_callable(
        project_id="test", location="us", recognizer="", model="chirp_3",
        submit_timeout_sec=10, operation_timeout_sec=10,
    )
    first = asyncio.create_task(
        recognize("gs://bucket/audio", "trace", checkpoint=STTOperationCheckpoint(None, save))
    )
    async with asyncio.timeout(2):
        await polling.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        remote_done.set()
        result = await recognize(
            "gs://bucket/audio", "trace", checkpoint=STTOperationCheckpoint(names[0], save),
        )

    assert result["segments"] == []
    assert len(submissions) == 1
