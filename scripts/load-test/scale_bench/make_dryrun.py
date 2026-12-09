import sys, numpy as np, pyarrow.parquet as pq
from pathlib import Path
data, probe, out = map(Path, sys.argv[1:4])
v = np.load(probe / "emb_shards" / "docs_000000.npy")
pq.write_table(pq.read_table(data / "chunks.parquet").slice(0, len(v)), out / "chunks.parquet")
np.save(out / "doc_vectors_f16.npy", v); np.save(out / "query_vectors_f16.npy", v[:40])
print(v.shape)
