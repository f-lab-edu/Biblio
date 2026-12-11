"""평가 질문을 search-service 검색 경로로 실행해 순위 결과를 JSONL로 저장한다.

search-service 컨테이너 안에서 실행한다(서비스 코드와 설정을 그대로 쓴다).
운영 `/search`와 같은 단계(검색어 정규화 → 임베딩 → 키워드·벡터 검색 → RRF → 청크 조회)를
거치고, LLM 답변 생성과 검색 기록 저장만 뺀다.

    docker cp run_search_eval.py biblio-search-service-1:/tmp/
    docker cp questions.json biblio-search-service-1:/tmp/
    docker exec biblio-search-service-1 python /tmp/run_search_eval.py \
        --questions /tmp/questions.json --out /tmp/search_results.jsonl \
        --project-id <uuid> --user-id <uuid>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

from src.bootstrap import build_production_container
from src.common.observability import SearchRequestContext
from src.core.config import get_settings
from src.core.dependencies import DependencyContainer
from src.infra.db.search_repository import SearchRepository
from src.schemas.search_dto import normalize_query
from src.services.search_observability import SearchTimingRecorder
from src.services.search_orchestrator import SearchOrchestrator

# 임베딩 서버가 입력과 무관한 벡터를 돌려주는 고장을 측정 전에 걸러 낸다
SANITY_TEXTS = ("벨로키랍토르 몸길이", "TCP three way handshake")
SANITY_MAX_COSINE = 0.95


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


async def search_one(orchestrator: SearchOrchestrator, context: SearchRequestContext, query: str) -> dict:
    timings = SearchTimingRecorder(context)
    started_at = perf_counter()
    _, fts_results, ann_results = await orchestrator._retrieve_once(context=context, query=query, timings=timings)
    merged = orchestrator._merge(fts_results, ann_results)
    records = await orchestrator._sot_gate(context, merged, timings) if merged else []
    ordered = orchestrator._order_records(merged, records)
    return {
        "results": [
            {"chunk_id": str(r.chunk_id), "video_id": str(r.video_id), "start_ms": r.start_ms, "end_ms": r.end_ms}
            for r in ordered
        ],
        "fts_chunk_ids": [str(c.chunk_id) for c in sorted(fts_results, key=lambda c: c.rank)],
        "ann_chunk_ids": [str(c.chunk_id) for c in sorted(ann_results, key=lambda c: c.rank)],
        "elapsed_ms": round((perf_counter() - started_at) * 1000, 1),
    }


async def run(args: argparse.Namespace) -> None:
    container = build_production_container(get_settings())
    await container.astart()
    try:
        similarity = await check_embedding_sanity(container)
        print(f"embedding sanity cos={similarity:.4f}")
        orchestrator = build_orchestrator(container)
        questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
        with Path(args.out).open("w", encoding="utf-8") as out:
            for question in questions:
                context = SearchRequestContext(
                    trace_id=f"eval-{question['qid']}",
                    req_id=uuid4(),
                    user_id=UUID(args.user_id),
                    project_id=UUID(args.project_id),
                )
                row = await search_one(orchestrator, context, normalize_query(question["query"]))
                out.write(json.dumps({"qid": question["qid"], **row}, ensure_ascii=False) + "\n")
        print(f"done {len(questions)}")
    finally:
        await container.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--user-id", required=True)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
