#!/bin/sh
# One-time setup: creates .venv, installs the dashboard's packages, checks the tools the pipeline needs.
# Safe to run again.
set -e
cd "$(dirname "$0")"

say()  { printf '%s\n' "$*"; }
ok()   { printf '  [ok]   %s\n' "$*"; }
warn() { printf '  [todo] %s\n' "$*"; }

say "1. Python"
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if command -v uv >/dev/null 2>&1; then
  [ -d .venv ] || uv venv --python 3.12 .venv
  uv pip install --python .venv/bin/python -q -r requirements.txt
elif [ -n "$PY" ]; then
  [ -d .venv ] || "$PY" -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -r requirements.txt
else
  say "  Python 3.10 or newer is needed (or install uv: https://docs.astral.sh/uv/). Stopping."
  exit 1
fi
ok "$(.venv/bin/python --version) in .venv, packages installed"

say "2. treg (all Instagram data comes through it)"
if ! command -v treg >/dev/null 2>&1; then
  warn "treg is not installed: curl -fsSL https://treg.to/install.sh | sh   then   treg login"
elif treg balance --json >/dev/null 2>&1; then
  ok "treg signed in, balance \$$(treg balance --json | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["balance_usd"])')"
else
  warn "treg is installed but not signed in: treg login"
fi

say "3. Claude (sorts reels into formats)"
if [ -n "$ANTHROPIC_API_KEY" ] || [ -d "$HOME/.config/anthropic" ]; then
  .venv/bin/python -m pip show anthropic >/dev/null 2>&1 || uv pip install --python .venv/bin/python -q anthropic 2>/dev/null || true
  ok "Anthropic API credentials found: the API will be used"
elif command -v claude >/dev/null 2>&1; then
  ok "Claude Code found: 'claude -p' will be used (log in once by running: claude)"
else
  warn "neither found: install Claude Code (https://claude.com/claude-code) and log in, or set ANTHROPIC_API_KEY"
fi

say "4. Tests"
.venv/bin/python -m unittest discover -s tests -q 2>&1 | tail -1

mkdir -p data
chmod +x dashboard.sh
say ""
say "Done. Start the dashboard with:  ./dashboard.sh   then open http://localhost:8501"
