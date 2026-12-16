#!/usr/bin/env bash
set -euo pipefail

# Override the narrow default measurement for this run and retain its gate below.
test_status=0
uv run --locked pytest --cov=telegram_mcp --cov=main --cov=sanitize \
    --cov=migrate_session --cov=session_string_generator --cov-report=xml \
    --cov-fail-under=0 "$@" || test_status=$?

core='main.py,sanitize.py,telegram_mcp/runtime.py'
overall=$(uv run --locked coverage report --format=total --precision=2 --fail-under=0)
focused=$(uv run --locked coverage report --format=total --precision=2 --include="$core" --fail-under=0)
printf 'Full project coverage: %s%% (informational)\nCore module coverage: %s%% (minimum 80%%)\n' \
    "$overall" "$focused" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
uv run --locked coverage report --include="$core" --precision=2 --fail-under=80
exit "$test_status"
