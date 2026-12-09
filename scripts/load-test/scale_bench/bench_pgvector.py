"""규모 데이터로 exact KNN과 HNSW·IVFFlat의 지연·재현율을 예비 측정한다.

실제 서비스 검색 SQL(search_repository.py의 vector 검색)을 그대로 쓰고,
한 프로젝트에 벡터를 단계별로 추가하며 잰다. Postgres는 이미지 기본 설정이다.
"""
import json
import os
import re
import statistics
import sys
import time
import uuid
from bench_paths import artifact_dir

import numpy as np
import psycopg
import pyarrow.parquet as pq

DSN, DATA, OUT = sys.argv[1], artifact_dir(sys.argv[2]), artifact_dir(sys.argv[3])
STAGES = [int(s) for s in os.environ.get("BENCH_STAGES", "10000,30000,90000").split(",")]
TOP_K = 20  # search-service SEARCH_TOP_K 기본값
INDEX_NAME = "bench-bge-m3"
WARMUP = 20
HNSW_EF = [40, 100, 200]
BUILD_MAINTENANCE_WORK_MEM = "1GB"

GATE = """
    p.search_serving_state = 'SERVABLE'
    AND p.lifecycle_state = 'ACTIVE'
    AND NOT EXISTS (SELECT 1 FROM video project_video
                    WHERE project_video.project_id = p.id AND project_video.status != 'READY')
"""


def service_sql(distance_expr: str) -> str:
    return f"""
        SELECT vie.chunk_id
        FROM vector_index_entry vie
        JOIN video v ON vie.video_id = v.id
        JOIN project p ON v.project_id = p.id
        WHERE vie.user_id = %(user_id)s AND vie.project_id = %(project_id)s
          AND v.project_id = %(project_id)s AND p.user_id = %(user_id)s
          AND vie.index_name = %(index_name)s
          AND vie.project_id IS NOT DISTINCT FROM v.project_id
          AND v.status = 'READY' AND {GATE}
        ORDER BY {distance_expr}
        LIMIT %(top_k)s
    """


EXACT_SQL = service_sql("vie.embedding_vector <=> CAST(%(q)s AS vector)")
ANN_SQL = service_sql("(vie.embedding_vector::vector(1024)) <=> CAST(%(q)s AS vector(1024))")
# 조인·서빙 조건 없이 vector_index_entry만 보는 형태. 인덱스가 쓰일 수 있는 쿼리 모양인지 비교용이다.
SIMPLE_ANN_SQL = """
    SELECT chunk_id FROM vector_index_entry
    WHERE project_id = %(project_id)s AND index_name = %(index_name)s
    ORDER BY (embedding_vector::vector(1024)) <=> CAST(%(q)s AS vector(1024))
    LIMIT %(top_k)s
"""
ANN_FORMS = {"service_sql": ANN_SQL, "simple_sql": SIMPLE_ANN_SQL}


def vec_text(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v.astype(np.float32)) + "]"


def run_queries(cur, sql, params, queries):
    for q in queries[:WARMUP]:
        cur.execute(sql, {**params, "q": q})
        cur.fetchall()
    lat, results = [], []
    for q in queries:
        t = time.perf_counter()
        cur.execute(sql, {**params, "q": q})
        rows = cur.fetchall()
        lat.append((time.perf_counter() - t) * 1000)
        results.append([r[0] for r in rows])
    lat.sort()
    return {
        "p50_ms": round(statistics.median(lat), 2),
        "p95_ms": round(lat[int(len(lat) * 0.95) - 1], 2),
        "mean_ms": round(statistics.mean(lat), 2),
    }, results


def recall(truth, got):
    return round(statistics.mean(len(set(t) & set(g)) / len(t) for t, g in zip(truth, got) if t), 4)


def explain(cur, sql, params, q):
    cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, {**params, "q": q})
    return re.sub(r"'\[[^']*\]'", "'<query vector>'", "\n".join(r[0] for r in cur.fetchall()))


def measure_ann(cur, params, queries, truth, out_dir, label, index_name):
    result = {}
    for form, sql in ANN_FORMS.items():
        stats, got = run_queries(cur, sql, params, queries)
        plan = explain(cur, sql, params, queries[0])
        (out_dir / f"explain_{label}_{form}.txt").write_text(plan)
        result[form] = {**stats, "recall_at_20": recall(truth, got), "index_used": index_name in plan}
    return result


def index_info(cur, name):
    cur.execute("SELECT pg_relation_size(%s)", (name,))
    return round(cur.fetchone()[0] / 2**20, 1)


def load_until(cur, size, state, chunks, vectors, user_id, project_id):
    start = state["loaded"]
    if start >= size:
        return
    video_ids = state["video_ids"]
    new_videos = []
    for i in range(start, size):
        src = chunks["video_id"][i]
        if src not in video_ids:
            video_ids[src] = uuid.uuid4()
            new_videos.append((video_ids[src], user_id, f"bench-{src}", "GENERAL", "EXTERNAL_URL", "READY", project_id))
    with cur.copy("COPY video (id, user_id, title, category, input_type, status, project_id) FROM STDIN") as cp:
        for row in new_videos:
            cp.write_row(row)
    chunk_ids = [uuid.uuid4() for _ in range(start, size)]
    with cur.copy("COPY chunk (id, video_id, chunk_index, text, enriched_text, start_ms, end_ms,"
                  " chunking_version, stt_model_version, embedding_model_version) FROM STDIN") as cp:
        for k, i in enumerate(range(start, size)):
            t = chunks["text"][i]
            cp.write_row((chunk_ids[k], video_ids[chunks["video_id"][i]], chunks["chunk_index"][i], t, t,
                          0, 0, "v1", "whisper-large-v3x", "bge-m3"))
    with cur.copy("COPY vector_index_entry (chunk_id, video_id, embedding_model_version, user_id,"
                  " embedding_vector, index_name, project_id) FROM STDIN") as cp:
        for k, i in enumerate(range(start, size)):
            cp.write_row((chunk_ids[k], video_ids[chunks["video_id"][i]], "bge-m3", user_id,
                          vec_text(vectors[i]), INDEX_NAME, project_id))
    state["loaded"] = size


def bench_stage(cur, size, params, queries, out_dir):
    stage = {"vectors_in_project": size}
    cur.execute("ANALYZE")
    exact_stats, truth = run_queries(cur, EXACT_SQL, params, queries)
    stage["exact"] = exact_stats
    (out_dir / f"explain_exact_{size}.txt").write_text(explain(cur, EXACT_SQL, params, queries[0]))

    cur.execute(f"SET maintenance_work_mem = '{BUILD_MAINTENANCE_WORK_MEM}'")
    t = time.perf_counter()
    cur.execute("CREATE INDEX bench_hnsw ON vector_index_entry USING hnsw "
                f"((embedding_vector::vector(1024)) vector_cosine_ops) WHERE index_name = '{INDEX_NAME}'")
    stage["hnsw_build_s"] = round(time.perf_counter() - t, 1)
    stage["hnsw_size_mb"] = index_info(cur, "bench_hnsw")
    cur.execute("ANALYZE")
    stage["hnsw"] = {}
    for ef in HNSW_EF:
        cur.execute(f"SET hnsw.ef_search = {ef}")
        stage["hnsw"][f"ef_search={ef}"] = measure_ann(cur, params, queries, truth, out_dir,
                                                        f"hnsw_ef{ef}_{size}", "bench_hnsw")
    cur.execute("RESET hnsw.ef_search")
    cur.execute("DROP INDEX bench_hnsw")

    lists = max(10, size // 1000)
    t = time.perf_counter()
    cur.execute(f"CREATE INDEX bench_ivf ON vector_index_entry USING ivfflat "
                f"((embedding_vector::vector(1024)) vector_cosine_ops) WITH (lists = {lists}) "
                f"WHERE index_name = '{INDEX_NAME}'")
    stage["ivfflat_build_s"] = round(time.perf_counter() - t, 1)
    stage["ivfflat_lists"] = lists
    stage["ivfflat_size_mb"] = index_info(cur, "bench_ivf")
    cur.execute("ANALYZE")
    stage["ivfflat"] = {}
    for probes in sorted({1, 5, 10, int(lists ** 0.5)}):
        cur.execute(f"SET ivfflat.probes = {probes}")
        stage["ivfflat"][f"probes={probes}"] = measure_ann(cur, params, queries, truth, out_dir,
                                                            f"ivfflat_p{probes}_{size}", "bench_ivf")
    cur.execute("RESET ivfflat.probes")
    cur.execute("DROP INDEX bench_ivf")
    cur.execute("RESET maintenance_work_mem")
    return stage


def environment(cur):
    env = {}
    for key in ["server_version", "shared_buffers", "work_mem", "effective_cache_size",
                "max_parallel_workers_per_gather", "maintenance_work_mem"]:
        cur.execute(f"SHOW {key}")
        env[key] = cur.fetchone()[0]
    cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    env["pgvector"] = cur.fetchone()[0]
    env["hnsw_build_maintenance_work_mem"] = BUILD_MAINTENANCE_WORK_MEM
    return env


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    table = pq.read_table(DATA / "chunks.parquet", columns=["video_id", "chunk_index", "text"])
    chunks = {c: table.column(c).to_pylist() for c in table.column_names}
    vectors = np.load(DATA / "doc_vectors_f16.npy")
    queries = [vec_text(v) for v in np.load(DATA / "query_vectors_f16.npy")]
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM app_user ORDER BY created_at LIMIT 1")
        user_id = cur.fetchone()[0]
        project_id = uuid.uuid4()
        cur.execute("INSERT INTO project (id, user_id, title) VALUES (%s, %s, 'scale-bench')", (project_id, user_id))
        params = {"user_id": user_id, "project_id": project_id, "index_name": INDEX_NAME, "top_k": TOP_K}
        report = {"environment": environment(cur), "queries": len(queries), "top_k": TOP_K, "stages": []}
        state = {"loaded": 0, "video_ids": {}}
        for size in STAGES:
            size = min(size, len(vectors))
            t = time.perf_counter()
            load_until(cur, size, state, chunks, vectors, user_id, project_id)
            print(f"loaded {size} in {time.perf_counter() - t:.0f}s", flush=True)
            stage = bench_stage(cur, size, params, queries, OUT)
            report["stages"].append(stage)
            (OUT / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
            print(json.dumps(stage, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
