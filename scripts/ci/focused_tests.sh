#!/usr/bin/env bash
# Focused pytest runner for delegated test agents: one command, quiet output.
#
# Usage: scripts/ci/focused_tests.sh [pytest args...]
# Env:   FOCUSED_PYTHON   interpreter override (default: repo .venv)
#        FOCUSED_ENV_FILE dotenv override (default: repo .env, then main worktree .env)
#        FOCUSED_TAIL   log lines printed on exit (default: 15)
#        FOCUSED_MAX_FAILED  failing node ids printed on exit (default: 10)
#
# The full log stays in a temp file; only a short tail and the failing node ids
# reach the agent context. Exit code is pytest's.

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$ROOT" || exit 2

MAIN_ROOT="$(git -C "$ROOT" worktree list --porcelain 2>/dev/null | awk '/^worktree /{print $2; exit}')"
[ -n "${MAIN_ROOT:-}" ] || MAIN_ROOT="$ROOT"

ENV_FILE="${FOCUSED_ENV_FILE:-}"
if [ -z "$ENV_FILE" ]; then
    for candidate in "$ROOT/.env" "$MAIN_ROOT/.env"; do
        if [ -f "$candidate" ]; then
            ENV_FILE="$candidate"
            break
        fi
    done
fi
if [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

PYTHON=""
for candidate in "${FOCUSED_PYTHON:-}" "$ROOT/.venv/bin/python" "$MAIN_ROOT/.venv/bin/python"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
        PYTHON="$candidate"
        break
    fi
done
[ -n "$PYTHON" ] || PYTHON="python3"

LOG="$(mktemp "${TMPDIR:-/tmp}/focused-tests.XXXXXX")"
trap 'rm -f "$LOG"' EXIT

echo "pytest $*"
"$PYTHON" -m pytest -p no:cacheprovider -o addopts='' -q --tb=line --no-header "$@" >"$LOG" 2>&1
RC=$?

if [ "$RC" -ne 0 ]; then
    echo "--- failing ---"
    grep -E '^(FAILED|ERROR) ' "$LOG" | head -n "${FOCUSED_MAX_FAILED:-10}" || true
fi
echo "--- tail ---"
tail -n "${FOCUSED_TAIL:-15}" "$LOG"
echo "EXIT=$RC"
exit "$RC"
