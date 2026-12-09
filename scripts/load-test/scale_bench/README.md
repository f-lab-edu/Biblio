# scale_bench

로컬 Docker의 pgvector에서 벡터 검색 지연과 재현율을 재는 2기(2026-12 로컬 재구축) 측정 도구다.
GCP 부하 테스트 도구(`runner.py`)와 무관하게 단독으로 돈다.

| 파일 | 하는 일 |
| --- | --- |
| `embed.py` | `chunks.parquet`, `queries.parquet`를 BGE-M3(GPU, fp16)로 임베딩한다. 5,000개 단위로 저장해 중단 뒤 이어서 돈다 |
| `fresh_db.sh` | 측정용 pgvector 컨테이너를 다시 만들고 7/9 덤프 스키마를 복원한다 |
| `bench_pgvector.py` | 1만·3만·9만 단계로 적재하며 exact, HNSW, IVFFlat의 지연·재현율·실행 계획을 잰다 |
| `hnsw_forced_90k.py` | 9만 단계 HNSW를 준비된 문장 없이, 설정마다 새 연결로 다시 잰다 |
| `check_generic_plan.py` | 준비된 문장의 일반 계획이 결과에 영향을 주는지 확인한다 |
| `make_dryrun.py` | 소량 데이터로 시험 실행용 입력을 만든다 |
| `bench_paths.py` | 입력·출력 경로를 `artifacts/load-tests/` 아래로 제한한다. 밖의 경로를 주면 실행을 멈춘다 |

## 실행 순서

```bash
D=artifacts/load-tests/2026-12-local-rebuild
python3 scripts/load-test/scale_bench/embed.py $D/data $D/data
scripts/load-test/scale_bench/fresh_db.sh $D/data/biblio-postgres-before-20gb-balanced-20260709.sql.gz
python3 scripts/load-test/scale_bench/bench_pgvector.py "postgresql://postgres:bench@localhost:55498/app" $D/data $D/results
```

- 입력 데이터, DB 덤프, 결과는 `artifacts/`(git 제외)에 둔다.
- `chunks.parquet`, `queries.parquet`를 만든 준비 스크립트는 남아 있지 않다. 원천은 `maywell/ko_youtube_transcription_sample`이다.
- 결과 해석: `docs/experiments/2026-12-local-rebuild/`
