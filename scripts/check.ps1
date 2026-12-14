# Run the same checks as CI (.github/workflows/ci.yml) on this PC: lint, then the full test suite.
#
#   .\scripts\check.ps1          lint + tests (the Postgres/Redis tests are skipped)
#   .\scripts\check.ps1 -Full    also starts throwaway Postgres 16 and Redis 7 containers (needs Docker),
#                                exactly like CI, runs every test, then removes the containers.
#
# Never point the tests at Supabase or any real database: they create and drop tables.
param([switch]$Full)
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

Write-Host "== Lint (errors only)" -ForegroundColor Cyan
ruff check . --select F,E9
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$started = $false
try {
    if ($Full) {
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
            Write-Host "Docker is not installed: running without Postgres/Redis (those tests are skipped)." -ForegroundColor Yellow
        } else {
            Write-Host "== Starting test Postgres and Redis" -ForegroundColor Cyan
            docker run -d --rm --name azhai-test-pg -e POSTGRES_USER=azhai -e POSTGRES_PASSWORD=azhai `
                -e POSTGRES_DB=azhai_test -p 55432:5432 postgres:16-alpine | Out-Null
            docker run -d --rm --name azhai-test-redis -p 56379:6379 redis:7-alpine | Out-Null
            $started = $true
            for ($i = 0; $i -lt 30; $i++) {
                docker exec azhai-test-pg pg_isready -U azhai 2>$null | Out-Null
                if ($LASTEXITCODE -eq 0) { break }
                Start-Sleep -Seconds 1
            }
            $env:AZHAI_TEST_DATABASE_URL = "postgresql://azhai:azhai@localhost:55432/azhai_test"
            $env:AZHAI_TEST_REDIS_URL = "redis://localhost:56379/0"
        }
    }
    Write-Host "== Tests" -ForegroundColor Cyan
    pytest -q
    $code = $LASTEXITCODE
} finally {
    Remove-Item Env:AZHAI_TEST_DATABASE_URL, Env:AZHAI_TEST_REDIS_URL -ErrorAction SilentlyContinue
    if ($started) { docker rm -f azhai-test-pg azhai-test-redis 2>$null | Out-Null }
}
if ($code -eq 0) { Write-Host "All checks passed." -ForegroundColor Green }
exit $code
