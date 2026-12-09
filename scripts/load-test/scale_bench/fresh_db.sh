#!/usr/bin/env bash
# 측정용 pgvector 컨테이너를 새로 만들고 7/9 덤프 스키마를 복원한다.
# 사용법: fresh_db.sh <덤프 .sql.gz 경로>
# 덤프는 git에 올리지 않는다. 위치: artifacts/load-tests/2026-12-local-rebuild/data/
set -euo pipefail
DUMP="${1:?덤프 .sql.gz 경로가 필요하다}"
DK="/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe"
"$DK" rm -f biblio-scale-bench >/dev/null 2>&1 || true
"$DK" run -d --name biblio-scale-bench --shm-size=2g -e POSTGRES_PASSWORD=bench -p 55498:5432 pgvector/pgvector:pg16 >/dev/null
for i in $(seq 1 30); do "$DK" exec biblio-scale-bench pg_isready -U postgres >/dev/null 2>&1 && break; sleep 2; done
sleep 3
zcat "$DUMP" | "$DK" exec -i biblio-scale-bench psql -U postgres -d postgres -q > "$(dirname "$DUMP")/restore.log" 2>&1 || true
"$DK" exec biblio-scale-bench psql -U postgres -d app -qc "ALTER ROLE postgres PASSWORD 'bench'"
echo "fresh db ready"
