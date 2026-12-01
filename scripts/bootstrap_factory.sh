#!/usr/bin/env bash
# Set up the ghostcheck factory in a fresh clone (SETUP.md, steps 1-3). Safe to run again.
#   bash scripts/bootstrap_factory.sh            # local setup + checks
#   bash scripts/bootstrap_factory.sh --labels   # also create/refresh the factory labels on the GitHub repo (needs gh auth)
set -euo pipefail
cd "$(dirname "$0")/.."

say() { printf '\n== %s\n' "$*"; }
fail() { printf 'SETUP FAILED: %s\n' "$*" >&2; exit 1; }

say "1. Python 3.10+"
PY=${PYTHON:-}
if [ -z "$PY" ]; then
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then PY=$c; break; fi
  done
fi
[ -n "$PY" ] || fail "no python 3.10+ on PATH (set PYTHON=/path/to/python)"
"$PY" --version

say "2. Virtual env + install (project dependencies pinned, AGENTS.md rule 6; pip itself is upgraded to the latest)"
[ -d .venv ] || "$PY" -m venv .venv
if [ -x .venv/bin/python ]; then VPY=.venv/bin/python; else VPY=.venv/Scripts/python.exe; fi
"$VPY" -m pip install -q --upgrade pip
"$VPY" -m pip install -q -e ".[dev]"

say "3. Verify: offline test suite (AGENTS.md rule 4: no network)"
"$VPY" -m pytest -q

say "3b. Smoke test: an offline typo must be flagged and must not pass (exit 3 = not verified, fail closed)"
SMOKE=$(mktemp)
SMOKE_CACHE=$(mktemp -d)   # empty cache: the result must not depend on earlier lookups on this machine
trap 'rm -rf "$SMOKE" "$SMOKE_CACHE"' EXIT
set +e
GHOSTCHECK_CACHE="$SMOKE_CACHE" "$VPY" -m ghostcheck --offline --pip "pip install reqests" >"$SMOKE" 2>&1
code=$?
set -e
cat "$SMOKE"
case "$code" in
  1|3) grep -q "typosquat" "$SMOKE" || fail "no typosquat finding for reqests"; echo "smoke OK (exit $code: the typo is not passed as safe)";;
  *) fail "smoke test exit $code: 'pip install reqests' must not pass";;
esac

if [ "${1:-}" = "--labels" ]; then
  say "4. Factory labels on GitHub (FACTORY.md)"
  command -v gh >/dev/null || fail "gh CLI not installed"
  gh auth status >/dev/null 2>&1 || fail "gh is not logged in (gh auth login)"
  gh label create ready-for-agent --color 0E8A16 --description "Small, clear ticket the factory agent may pick up" --force
  gh label create agent-working  --color FBCA04 --description "Factory run holds this ticket (lock)" --force
  gh label create needs-human    --color D93F0B --description "The agent stopped and needs a person" --force
  gh label create monitor-alert  --color B60205 --description "Opened by a failed synthetic monitor run" --force
fi

say "Local setup done. Remaining owner steps (Qodo app, Qodo CLI login, branch protection, scheduler): SETUP.md 4-8."
