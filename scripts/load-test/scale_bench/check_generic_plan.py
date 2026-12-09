"""9만 개에서 준비된 문장(generic plan) 전환이 HNSW 사용을 막는지 확인한다."""
import json, statistics, sys, time
from bench_paths import artifact_dir
import numpy as np, psycopg

DSN, DATA, OUT = sys.argv[1], artifact_dir(sys.argv[2]), artifact_dir(sys.argv[3])
SQL = """SELECT chunk_id FROM vector_index_entry
         WHERE project_id = %(project_id)s AND index_name = 'bench-bge-m3'
         ORDER BY (embedding_vector::vector(1024)) <=> CAST(%(q)s AS vector(1024)) LIMIT 20"""
qs = ["[" + ",".join(f"{x:.6f}" for x in v.astype(np.float32)) + "]" for v in np.load(DATA / "query_vectors_f16.npy")[:60]]

def run(prepare_threshold, plan_cache_mode):
    with psycopg.connect(DSN, autocommit=True, prepare_threshold=prepare_threshold) as conn, conn.cursor() as cur:
        cur.execute(f"SET plan_cache_mode = {plan_cache_mode}")
        cur.execute("SELECT project_id FROM vector_index_entry WHERE index_name='bench-bge-m3' LIMIT 1")
        pid = cur.fetchone()[0]
        lat = []
        for q in qs:
            t = time.perf_counter(); cur.execute(SQL, {"project_id": pid, "q": q}); cur.fetchall()
            lat.append((time.perf_counter() - t) * 1000)
        return {"first5_ms": [round(x, 1) for x in lat[:5]], "after_p50_ms": round(statistics.median(lat[10:]), 1)}

out = {"note": "HNSW 기본 설정(m=16, ef_construction=64), ef_search=40, 질문 60개"}
for name, pt, mode in [("prepared_auto(psycopg 기본)", 5, "auto"), ("not_prepared", None, "auto"),
                       ("prepared_force_custom", 5, "force_custom_plan")]:
    out[name] = run(pt, mode); print(name, out[name], flush=True)
(OUT / "generic_plan_check.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
