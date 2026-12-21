#!/usr/bin/env bash
# Run the same checks as CI (.github/workflows/ci.yml): lint, then the full test suite.
#   scripts/check.sh          lint + tests (the Postgres/Redis tests are skipped)
#   scripts/check.sh --full   also starts throwaway Postgres 16 and Redis 7 containers (needs Docker)
# Never point the tests at Supabase or any real database: they create and drop tables.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "== Lint (errors only)"; ruff check . --select F,E9
cleanup() { docker rm -f azhai-test-pg azhai-test-redis >/dev/null 2>&1 || true; }
if [[ "${1:-}" == "--full" ]]; then
  if command -v docker >/dev/null; then
    trap cleanup EXIT
    docker run -d --rm --name azhai-test-pg -e POSTGRES_USER=azhai -e POSTGRES_PASSWORD=azhai \
      -e POSTGRES_DB=azhai_test -p 55432:5432 postgres:16-alpine >/dev/null
    docker run -d --rm --name azhai-test-redis -p 56379:6379 redis:7-alpine >/dev/null
    for _ in $(seq 30); do docker exec azhai-test-pg pg_isready -U azhai >/dev/null 2>&1 && break; sleep 1; done
    export AZHAI_TEST_DATABASE_URL=postgresql://azhai:azhai@localhost:55432/azhai_test
    export AZHAI_TEST_REDIS_URL=redis://localhost:56379/0
  else
    echo "Docker is not installed: running without Postgres/Redis (those tests are skipped)."
  fi
fi
echo "== Tests"; pytest -q && echo "All checks passed."
