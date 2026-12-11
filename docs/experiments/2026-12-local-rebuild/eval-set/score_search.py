"""검색 결과를 평가 질문 정답과 대조해 Recall@k와 MRR을 계산한다.

입력
- questions.json: 평가 질문. 질문마다 정답 구간 목록 `answers`를 가진다.
- 검색 결과 JSONL: 한 줄에 질문 하나.
  {"qid": "q001", "results": [{"video_id": "...", "start_ms": 0, "end_ms": 1000}, ...]}
  `results`는 검색 순위 순서다.

채점 규칙
- 검색 결과 하나가 정답 구간 중 하나와 같은 영상이고 시간이 겹치면 맞힌 것으로 본다.
- 정답이 여러 영상에 있으면 어느 영상을 찾아도 맞힌 것이다.
- no_answer 질문은 Recall·MRR 계산에서 빼고 개수만 따로 센다.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_QUESTIONS = Path(__file__).resolve().parent / "questions.json"
DEFAULT_RECALL_K = 5
NO_ANSWER_TYPE = "no_answer"


@dataclass(frozen=True)
class Span:
    video_id: str
    start_ms: int
    end_ms: int

    def overlaps(self, other: Span) -> bool:
        return (
            self.video_id == other.video_id
            and self.start_ms < other.end_ms
            and other.start_ms < self.end_ms
        )


@dataclass(frozen=True)
class QuestionScore:
    qid: str
    question_type: str
    first_hit_rank: int | None


def repo_path(raw_path: str) -> Path:
    resolved = Path(raw_path).resolve()
    if not resolved.is_relative_to(REPO_ROOT):
        raise SystemExit(f"경로는 저장소 {REPO_ROOT} 아래여야 한다: {resolved}")
    return resolved


def to_span(record: dict) -> Span:
    return Span(str(record["video_id"]), int(record["start_ms"]), int(record["end_ms"]))


def load_results(path: Path) -> dict[str, list[Span]]:
    results: dict[str, list[Span]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        results[row["qid"]] = [to_span(item) for item in row["results"]]
    return results


def first_hit_rank(answers: list[Span], ranked: list[Span]) -> int | None:
    for rank, result in enumerate(ranked, start=1):
        if any(result.overlaps(answer) for answer in answers):
            return rank
    return None


def score_questions(questions: list[dict], results: dict[str, list[Span]]) -> list[QuestionScore]:
    scores = []
    for question in questions:
        if question["type"] == NO_ANSWER_TYPE:
            continue
        answers = [to_span(answer) for answer in question["answers"]]
        rank = first_hit_rank(answers, results.get(question["qid"], []))
        scores.append(QuestionScore(question["qid"], question["type"], rank))
    return scores


def summarize(scores: list[QuestionScore], recall_k: int) -> dict:
    total = len(scores)
    if total == 0:
        return {"count": 0, f"recall@{recall_k}": None, "mrr": None}
    hits = sum(1 for score in scores if score.first_hit_rank and score.first_hit_rank <= recall_k)
    reciprocal = sum(1 / score.first_hit_rank for score in scores if score.first_hit_rank)
    return {
        "count": total,
        f"recall@{recall_k}": round(hits / total, 4),
        "mrr": round(reciprocal / total, 4),
    }


def build_report(questions: list[dict], results: dict[str, list[Span]], recall_k: int) -> dict:
    scores = score_questions(questions, results)
    by_type: dict[str, list[QuestionScore]] = defaultdict(list)
    for score in scores:
        by_type[score.question_type].append(score)
    asked = {question["qid"] for question in questions}
    return {
        "overall": summarize(scores, recall_k),
        "by_type": {name: summarize(items, recall_k) for name, items in sorted(by_type.items())},
        "no_answer_count": sum(1 for question in questions if question["type"] == NO_ANSWER_TYPE),
        "missing_results": sorted(asked - results.keys()),
        "misses": [score.qid for score in scores if score.first_hit_rank is None],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("results", help="검색 결과 JSONL 경로")
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS), help="평가 질문 JSON 경로")
    parser.add_argument("--k", type=int, default=DEFAULT_RECALL_K, help="Recall@k의 k")
    args = parser.parse_args()

    questions = json.loads(repo_path(args.questions).read_text(encoding="utf-8"))
    results = load_results(repo_path(args.results))
    report = build_report(questions, results, args.k)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
