from dataclasses import dataclass

from src.infra.ai.google_stt_adapter import (
    KeptRangeMs,
    STTTranscriptionResult,
    TranscriptWordDTO,
    is_word_in_range,
    segments_from_words,
)


def ownership_range_ms(
    *,
    start_ms: int,
    end_ms: int,
    previous_end_ms: int | None,
    next_start_ms: int | None,
) -> KeptRangeMs:
    """Return the video-time range a part owns when overlapping parts are merged.

    Each overlap is split at its midpoint: the earlier part keeps the first half
    and the later part keeps the second half.
    """
    lower_ms = 0 if previous_end_ms is None else (start_ms + previous_end_ms) / 2
    upper_ms = end_ms if next_start_ms is None else (next_start_ms + end_ms) / 2
    return lower_ms, upper_ms


@dataclass(frozen=True, slots=True)
class AudioPart:
    index: int
    start_ms: int
    end_ms: int
    storage_path: str


class TranscriptMergeService:
    def merge(
        self,
        *,
        parts: list[AudioPart],
        results: list[STTTranscriptionResult],
        duration_ms: int,
    ) -> STTTranscriptionResult:
        if len(parts) != len(results):
            raise ValueError("Audio part and STT result counts must match")
        words: list[TranscriptWordDTO] = []
        for position, (part, result) in enumerate(zip(parts, results, strict=True)):
            if result.words is None:
                raise ValueError("Long audio STT response must include word time offsets")
            words.extend(
                self.owned_words_for_part(
                    part=part,
                    relative_words=result.words,
                    duration_ms=duration_ms,
                    previous_part=parts[position - 1] if position else None,
                    next_part=parts[position + 1] if position + 1 < len(parts) else None,
                )
            )
        words.sort(key=lambda word: (word.start_ms, word.end_ms, word.text))
        model_version = results[0].stt_model_version if results else ""
        return STTTranscriptionResult(
            segments=segments_from_words(words),
            stt_model_version=model_version,
            words=words,
        )

    def owned_words_for_part(
        self,
        *,
        part: AudioPart,
        relative_words: list[TranscriptWordDTO] | tuple[TranscriptWordDTO, ...],
        duration_ms: int,
        previous_part: AudioPart | None,
        next_part: AudioPart | None,
    ) -> list[TranscriptWordDTO]:
        owned_range = ownership_range_ms(
            start_ms=part.start_ms,
            end_ms=part.end_ms,
            previous_end_ms=previous_part.end_ms if previous_part is not None else None,
            next_start_ms=next_part.start_ms if next_part is not None else None,
        )
        owned_words: list[TranscriptWordDTO] = []
        for word in relative_words:
            global_word = self._to_global_word(word, part.start_ms, duration_ms)
            if is_word_in_range(global_word, owned_range):
                owned_words.append(global_word)
        return owned_words

    @staticmethod
    def _to_global_word(
        word: TranscriptWordDTO,
        offset_ms: int,
        duration_ms: int,
    ) -> TranscriptWordDTO:
        start_ms = min(max(word.start_ms + offset_ms, 0), duration_ms)
        end_ms = min(max(word.end_ms + offset_ms, start_ms), duration_ms)
        return TranscriptWordDTO(text=word.text, start_ms=start_ms, end_ms=end_ms)
