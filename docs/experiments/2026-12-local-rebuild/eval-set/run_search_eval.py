"""평가 질문을 search-service 검색 경로로 실행해 순위 결과(선택: LLM 답변)를 JSONL로 저장한다.

search-service 컨테이너 안에서 실행한다(서비스 코드와 설정을 그대로 쓴다).
운영 `/search`와 같은 단계(검색어 정규화 → 임베딩 → 키워드·벡터 검색 → RRF → 청크 조회)를
거치고, 검색 기록 저장은 뺀다. `--with-answer`를 주면 운영과 같은 프롬프트로 LLM 답변까지 만든다.

    docker cp run_search_eval.py biblio-search-service-1:/tmp/
    docker cp questions.json biblio-search-service-1:/tmp/
    docker exec -w /app -e PYTHONPATH=/app biblio-search-service-1 python /tmp/run_search_eval.py \
        --questions /tmp/questions.json --out /tmp/search_results.jsonl \
        --project-id <uuid> --user-id <uuid>

답변 수집: `--with-answer --code-version $(git rev-parse --short HEAD)`를 더한다.
컨테이너를 다시 띄우지 않고 LLM 설정만 바꿀 때는 `docker exec -e LLM_PROVIDER=mock ...`처럼
실행 시점 환경변수로 덮어쓴다. `--limit N`은 앞에서 N문항만 돈다.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

from src.bootstrap import build_production_container
from src.common.observability import SearchRequestContext
from src.core.config import Settings, get_settings
from src.core.dependencies import DependencyContainer
from src.infra.db.search_repository import ChunkRecord, SearchRepository
from src.middlewares.error_handler import ApiError
from src.schemas.search_dto import normalize_query
from src.services import prompt_builder
from src.services.prompt_builder import build_context_blocks
from src.services.search_observability import SearchTimingRecorder
from src.services.search_orchestrator import SearchOrchestrator
from src.services.used_refs_parser import count_answer_blocks, count_used_refs_blocks

# 임베딩 서버가 입력과 무관한 벡터를 돌려주는 고장을 측정 전에 걸러 낸다
SANITY_TEXTS = ("벨로키랍토르 몸길이", "TCP three way handshake")
SANITY_MAX_COSINE = 0.95
PROMPT_VERSION_LENGTH = 12


@dataclass(frozen=True, slots=True)
class RetrievalOutcome:
    ordered_records: list[ChunkRecord]
    row: dict


def build_orchestrator(container: DependencyContainer) -> SearchOrchestrator:
    settings = container.settings
    return SearchOrchestrator(
        repo=SearchRepository(container.db_session_factory),
        serving_target_provider=container.serving_target_provider,
        embedding_client=container.embedding_client,
        llm_adapter=container.llm_adapter,
        search_top_k=settings.search_top_k,
        final_top_k=settings.final_top_k,
        rrf_k=settings.rrf_k,
        snapshot_ttl_hours=settings.search_snapshot_ttl_hours,
    )


def cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    return dot / math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))


async def check_embedding_sanity(container: DependencyContainer) -> float:
    targets = container.serving_target_provider.get()
    model_version = targets.target_entries[0][1].model_version
    vectors = [
        (await container.embedding_client.embed_query(text, trace_id="eval-sanity", model_version=model_version)).embedding
        for text in SANITY_TEXTS
    ]
    similarity = cosine(vectors[0], vectors[1])
    if similarity > SANITY_MAX_COSINE:
        raise SystemExit(f"임베딩 서버가 서로 다른 문장에 거의 같은 벡터를 돌려준다(cos={similarity:.6f}). 서버를 다시 켠 뒤 실행한다.")
    return similarity


def describe_llm(settings: Settings) -> dict:
    """답변 JSONL에 남길 LLM 설정. 공급자별 생성 설정이 달라 공급자마다 기록 항목을 나눈다."""
    if settings.llm_provider == "gemini":
        return {
            "llm_provider": "gemini",
            "model": settings.gemini_model_name,
            "generation": {
                "temperature": settings.llm_temperature,
                "max_output_tokens": settings.llm_max_output_tokens,
                "location": settings.gcp_location,
            },
        }
    if settings.llm_provider == "claude":
        return {
            "llm_provider": "claude",
            "model": settings.claude_model_name,
            "generation": {
                "effort": settings.llm_effort,
                "max_output_tokens": settings.llm_max_output_tokens,
            },
        }
    return {"llm_provider": settings.llm_provider, "model": None, "generation": {}}


def compute_prompt_version() -> str:
    """프롬프트 템플릿(prompt_builder 모듈 전체) 해시. 모듈의 주석만 바꿔도 값이 바뀐다."""
    source = inspect.getsource(prompt_builder)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:PROMPT_VERSION_LENGTH]


async def search_one(orchestrator: SearchOrchestrator, context: SearchRequestContext, query: str) -> RetrievalOutcome:
    timings = SearchTimingRecorder(context)
    started_at = perf_counter()
    _, fts_results, ann_results = await orchestrator._retrieve_once(context=context, query=query, timings=timings)
    merged = orchestrator._merge(fts_results, ann_results)
    records = await orchestrator._sot_gate(context, merged, timings) if merged else []
    ordered = orchestrator._order_records(merged, records)
    row = {
        "results": [
            {"chunk_id": str(r.chunk_id), "video_id": str(r.video_id), "start_ms": r.start_ms, "end_ms": r.end_ms}
            for r in ordered
        ],
        "fts_chunk_ids": [str(c.chunk_id) for c in sorted(fts_results, key=lambda c: c.rank)],
        "ann_chunk_ids": [str(c.chunk_id) for c in sorted(ann_results, key=lambda c: c.rank)],
        "elapsed_ms": round((perf_counter() - started_at) * 1000, 1),
    }
    return RetrievalOutcome(ordered_records=ordered, row=row)


def serialize_contexts(ordered_records: list[ChunkRecord]) -> list[dict]:
    """LLM에 실제로 넘긴 청크. text는 프롬프트에 들어간 값(enriched_text 우선)이다."""
    records_by_chunk_id = {record.chunk_id: record for record in ordered_records}
    return [
        {
            "ref": block.ref,
            "chunk_id": str(block.chunk_id),
            "video_id": str(records_by_chunk_id[block.chunk_id].video_id),
            "start_ms": block.start_ms,
            "end_ms": block.end_ms,
            "text": block.text,
        }
        for block in build_context_blocks(ordered_records)
    ]


async def answer_one(
    orchestrator: SearchOrchestrator,
    context: SearchRequestContext,
    query: str,
    ordered_records: list[ChunkRecord],
) -> dict:
    """운영과 같은 프롬프트·호출·파싱으로 답변을 만든다. 원문 응답을 남기려고 단계를 나눠 부른다."""
    if not ordered_records:
        return {"contexts": [], "raw_llm_text": None, "answer": None, "used_refs": [], "format_ok": None,
                "llm_ms": None, "input_tokens": None, "output_tokens": None, "error": "no_retrieval_results"}

    timings = SearchTimingRecorder(context)
    prompt = orchestrator._build_prompt(query, ordered_records)
    started_at = perf_counter()
    llm_result = None
    try:
        llm_result = await orchestrator._call_llm(prompt, context.trace_id, timings)
        answer, used_refs = orchestrator._parse_answer(llm_result.text, prompt.context_count, context.trace_id)
        error = None
    except ApiError as exc:
        answer, used_refs, error = None, [], f"{type(exc).__name__}: {exc}"
    raw_llm_text = llm_result.text if llm_result else None
    return {
        "contexts": serialize_contexts(ordered_records),
        "raw_llm_text": raw_llm_text,
        "answer": answer,
        "used_refs": used_refs,
        "format_ok": is_format_ok(raw_llm_text),
        "llm_ms": round((perf_counter() - started_at) * 1000, 1),
        "input_tokens": llm_result.input_tokens if llm_result else None,
        "output_tokens": llm_result.output_tokens if llm_result else None,
        "error": error,
    }


def is_format_ok(raw_llm_text: str | None) -> bool | None:
    """출력 형식(<ANSWER> 1개, <USED_REFS_JSON> 1개)을 지켰는가. 응답이 없으면 판정하지 않는다."""
    if raw_llm_text is None:
        return None
    return count_answer_blocks(raw_llm_text) == 1 and count_used_refs_blocks(raw_llm_text) == 1


def build_run_info(settings: Settings, code_version: str | None) -> dict:
    return {
        "run_date": datetime.now(UTC).isoformat(timespec="seconds"),
        "code_version": code_version,
        "prompt_version": compute_prompt_version(),
        **describe_llm(settings),
    }


async def evaluate_question(
    orchestrator: SearchOrchestrator,
    question: dict,
    args: argparse.Namespace,
    run_info: dict | None,
) -> dict:
    context = SearchRequestContext(
        trace_id=f"eval-{question['qid']}",
        req_id=uuid4(),
        user_id=UUID(args.user_id),
        project_id=UUID(args.project_id),
    )
    query = normalize_query(question["query"])
    retrieval = await search_one(orchestrator, context, query)
    row = {"qid": question["qid"], **retrieval.row}
    if run_info is None:
        return row

    answer_row = await answer_one(orchestrator, context, query, retrieval.ordered_records)
    retrieval_fields = {key: value for key, value in retrieval.row.items() if key != "elapsed_ms"}
    retrieve_ms = retrieval.row["elapsed_ms"]
    return {
        **run_info,
        "qid": question["qid"],
        "type": question["type"],
        "query": question["query"],
        **retrieval_fields,
        **answer_row,
        "retrieve_ms": retrieve_ms,
        "total_ms": round(retrieve_ms + (answer_row["llm_ms"] or 0), 1),
    }


async def run(args: argparse.Namespace) -> None:
    container = build_production_container(get_settings())
    await container.astart()
    try:
        similarity = await check_embedding_sanity(container)
        print(f"embedding sanity cos={similarity:.4f}")
        orchestrator = build_orchestrator(container)
        run_info = build_run_info(container.settings, args.code_version) if args.with_answer else None
        questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
        if args.limit is not None:
            questions = questions[: args.limit]
        with Path(args.out).open("w", encoding="utf-8") as out:
            for question in questions:
                row = await evaluate_question(orchestrator, question, args, run_info)
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"done {len(questions)}")
    finally:
        await container.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--with-answer", action="store_true", help="LLM 답변까지 만들어 함께 저장한다")
    parser.add_argument("--code-version", help="답변 JSONL에 남길 저장소 커밋(컨테이너 안에는 git이 없다)")
    parser.add_argument("--limit", type=int, help="앞에서 N문항만 실행한다")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
