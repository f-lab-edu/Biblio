"""chunks/queries를 BGE-M3로 임베딩한다. 5,000개 단위로 저장해 중단돼도 이어서 돈다."""
import json, sys, time
from bench_paths import artifact_dir
import numpy as np, pyarrow.parquet as pq, torch
from FlagEmbedding import BGEM3FlagModel

DATA, OUT = artifact_dir(sys.argv[1]), artifact_dir(sys.argv[2]); LIMIT = int(sys.argv[3]) if len(sys.argv) > 3 else None
DOC_MAX_LEN, QUERY_MAX_LEN, BATCH, SHARD = 1024, 512, 16, 5000
shard_dir = OUT / "emb_shards"; shard_dir.mkdir(parents=True, exist_ok=True)
model = BGEM3FlagModel("BAAI/bge-m3", use_fp16=True, devices=["cuda:0"])
info = {"device": torch.cuda.get_device_name(0), "torch": torch.__version__, "use_fp16": True,
        "doc_max_length": DOC_MAX_LEN, "query_max_length": QUERY_MAX_LEN, "batch_size": BATCH}

def enc(texts, max_len):
    return np.asarray(model.encode(texts, batch_size=BATCH, max_length=max_len)["dense_vecs"], dtype=np.float16)

texts = pq.read_table(DATA / "chunks.parquet", columns=["text"]).column(0).to_pylist()
if LIMIT: texts = texts[:LIMIT]
shard = min(SHARD, len(texts)); t0 = time.time(); done = 0
for s in range(0, len(texts), shard):
    f = shard_dir / f"docs_{s:06d}.npy"
    if f.exists(): continue
    ts = time.time(); part = texts[s:s+shard]; np.save(f, enc(part, DOC_MAX_LEN)); done += len(part)
    print(f"shard {s} {len(part)} in {time.time()-ts:.1f}s", flush=True)
el = time.time() - t0
info.update({"docs_embedded_this_run": done, "seconds": round(el, 1), "docs_per_sec": round(done/el, 2) if done else None,
             "peak_gpu_mem_mb": round(torch.cuda.max_memory_allocated()/2**20)})
if not LIMIT:
    np.save(OUT / "doc_vectors_f16.npy", np.concatenate([np.load(p) for p in sorted(shard_dir.glob("docs_*.npy"))]))
    qs = pq.read_table(DATA / "queries.parquet", columns=["query"]).column(0).to_pylist()
    np.save(OUT / "query_vectors_f16.npy", enc(qs, QUERY_MAX_LEN))
(OUT / "embed_meta.json").write_text(json.dumps(info, ensure_ascii=False, indent=1))
print(info, flush=True)
