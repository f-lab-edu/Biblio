"""9만 개에서 HNSW 지연·재현율을 잰다(단순 SQL).

준비된 문장의 계획 재사용을 막으려고 prepare_threshold=None으로 연결하고, 설정마다 새 연결을 쓴다.
"""
import json, statistics, sys, time
from bench_paths import artifact_dir
import numpy as np, psycopg

DSN, DATA, OUT = sys.argv[1], artifact_dir(sys.argv[2]), artifact_dir(sys.argv[3])
SQL = """SELECT chunk_id FROM vector_index_entry
         WHERE project_id = %(pid)s AND index_name = 'bench-bge-m3'
         ORDER BY (embedding_vector::vector(1024)) <=> CAST(%(q)s AS vector(1024)) LIMIT 20"""
qs = ["[" + ",".join(f"{x:.6f}" for x in v.astype(np.float32)) + "]" for v in np.load(DATA / "query_vectors_f16.npy")]

def run(cur, pid):
    lat, res = [], []
    for q in qs[:20]: cur.execute(SQL, {"pid": pid, "q": q}); cur.fetchall()
    for q in qs:
        t = time.perf_counter(); cur.execute(SQL, {"pid": pid, "q": q}); rows = cur.fetchall()
        lat.append((time.perf_counter() - t) * 1000); res.append({r[0] for r in rows})
    lat.sort()
    return {"p50_ms": round(statistics.median(lat), 2), "p95_ms": round(lat[int(len(lat) * .95) - 1], 2)}, res

def session(settings):
    conn = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    cur = conn.cursor()
    for s in settings: cur.execute(s)
    return conn, cur

conn, cur = session(["SET enable_indexscan = off", "SET enable_bitmapscan = off"])
cur.execute("SELECT project_id, count(*) FROM vector_index_entry WHERE index_name='bench-bge-m3' GROUP BY 1")
pid, n = cur.fetchone()
exact, truth = run(cur, pid); conn.close()
out = {"vectors": n, "queries": len(qs), "prepared_statements": "off", "exact_simple_sql": exact, "hnsw": {}}
for ef in (40, 100, 200):
    for label, extra in (("planner_default", []), ("seqscan_off", ["SET enable_seqscan = off"])):
        conn, cur = session([f"SET hnsw.ef_search = {ef}"] + extra)
        stats, got = run(cur, pid); conn.close()
        out["hnsw"][f"ef_search={ef}/{label}"] = {**stats, "recall_at_20": round(statistics.mean(len(t & g) / 20 for t, g in zip(truth, got)), 4)}
print(json.dumps(out, ensure_ascii=False))
(OUT / "hnsw_forced_90k.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
