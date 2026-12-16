#!/usr/bin/env bash
set -euo pipefail

# Build and start an isolated CI PostgreSQL container from infra/e2e-db
# (pgvector/pgvector:pg16 + SQL-installed PGMQ) with a disposable empty *_test DB.

usage() {
  cat <<'EOF' >&2
Usage: start_pgmq_ci_db.sh --container-name NAME --port PORT --test-db DB_NAME [--extra-db DB_NAME] [--image-tag TAG] [--validate-only]
EOF
  exit 2
}

container_name=""
port=""
test_db=""
extra_db=""
image_tag="biblio-ci-e2e-db"
validate_only="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --container-name)
      [[ $# -ge 2 ]] || usage
      container_name="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || usage
      port="$2"
      shift 2
      ;;
    --test-db)
      [[ $# -ge 2 ]] || usage
      test_db="$2"
      shift 2
      ;;
    --extra-db)
      [[ $# -ge 2 ]] || usage
      extra_db="$2"
      shift 2
      ;;
    --image-tag)
      [[ $# -ge 2 ]] || usage
      image_tag="$2"
      shift 2
      ;;
    --validate-only)
      validate_only="true"
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      ;;
  esac
done

[[ -n "${container_name}" && -n "${port}" && -n "${test_db}" ]] || usage

if [[ ! "${container_name}" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]]; then
  echo "Invalid container name: ${container_name}" >&2
  exit 1
fi

if [[ ! "${port}" =~ ^[0-9]+$ ]] || (( port < 1 || port > 65535 )); then
  echo "Invalid port: ${port}" >&2
  exit 1
fi

if [[ ! "${test_db}" =~ ^[a-z][a-z0-9_]*_test$ ]]; then
  echo "Refusing non-disposable test database name (must match ^[a-z][a-z0-9_]*_test$): ${test_db}" >&2
  exit 1
fi

if [[ -n "${extra_db}" ]]; then
  if [[ ! "${extra_db}" =~ ^[a-z][a-z0-9_]*$ ]]; then
    echo "Invalid extra database name: ${extra_db}" >&2
    exit 1
  fi
  if [[ "${extra_db}" == "${test_db}" ]]; then
    echo "Extra database must be distinct from the disposable test database: ${extra_db}" >&2
    exit 1
  fi
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/../.." && pwd)"
e2e_db_dir="${repo_root}/infra/e2e-db"

if [[ ! -f "${e2e_db_dir}/Dockerfile" ]] || [[ ! -f "${e2e_db_dir}/initdb/000-vector.sql" ]]; then
  echo "Missing existing repo DB initialization under ${e2e_db_dir}" >&2
  exit 1
fi

if [[ "${validate_only}" == "true" ]]; then
  echo "Validated CI DB config: container=${container_name} port=${port} test_db=${test_db} extra_db=${extra_db:-none} source=${e2e_db_dir}"
  exit 0
fi

docker rm -f "${container_name}" >/dev/null 2>&1 || true
docker build -t "${image_tag}" "${e2e_db_dir}"
docker run -d --rm \
  --name "${container_name}" \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=postgres \
  -e "POSTGRES_DB=${test_db}" \
  -p "127.0.0.1:${port}:5432" \
  "${image_tag}" >/dev/null

ready="false"
for _ in $(seq 1 60); do
  if [[ "$(docker inspect -f '{{.State.Running}}' "${container_name}" 2>/dev/null || true)" != "true" ]]; then
    echo "CI PostgreSQL container exited unexpectedly:" >&2
    docker logs "${container_name}" >&2 || true
    exit 1
  fi
  # Using -h 127.0.0.1 ensures PostgreSQL finished /docker-entrypoint-initdb.d
  # and started listening on TCP.
  if docker exec "${container_name}" pg_isready -h 127.0.0.1 -p 5432 -U postgres -d "${test_db}" >/dev/null 2>&1; then
    ready="true"
    break
  fi
  sleep 1
done

if [[ "${ready}" != "true" ]]; then
  echo "Timed out waiting for CI PostgreSQL container ${container_name}:" >&2
  docker logs "${container_name}" >&2 || true
  exit 1
fi

verify_sql="
SELECT
  (SELECT count(*) FROM pg_extension WHERE extname = 'vector') = 1
  AND to_regclass('pgmq.meta') IS NOT NULL
  AND to_regprocedure('pgmq.create(text)') IS NOT NULL
  AND NOT EXISTS (
    SELECT 1
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f', 'm', 'v')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND n.nspname NOT LIKE 'pg_temp%'
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend AS d
        WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
      )
      AND NOT (n.nspname = 'pgmq' AND c.relname IN ('meta', 'notify_insert_throttle'))
  );
"

verify_result="$(
  docker exec "${container_name}" \
    psql -v ON_ERROR_STOP=1 -U postgres -d "${test_db}" -tAc "${verify_sql}"
)"

if [[ "${verify_result}" != "t" ]]; then
  echo "CI test database ${test_db} failed pgvector/PGMQ/empty-table verification (got: ${verify_result})" >&2
  exit 1
fi

if [[ -n "${extra_db}" ]]; then
  created="false"
  for _ in $(seq 1 5); do
    if docker exec "${container_name}" \
      psql -v ON_ERROR_STOP=1 -U postgres -d postgres \
      -c "CREATE DATABASE \"${extra_db}\" TEMPLATE \"${test_db}\";" >/dev/null 2>&1; then
      created="true"
      break
    fi
    sleep 0.2
  done
  if [[ "${created}" != "true" ]]; then
    echo "Failed to create extra database ${extra_db} from template ${test_db}" >&2
    exit 1
  fi
fi

echo "CI PostgreSQL ready: container=${container_name} port=127.0.0.1:${port} test_db=${test_db} extra_db=${extra_db:-none}"
