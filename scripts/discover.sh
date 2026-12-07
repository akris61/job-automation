#!/bin/zsh
# Incremental discovery, every four hours (launchd: local.job-automation.discover). No LLM, no browser, no applications.
cd "$(dirname "$0")/.." || exit 1
export APPLYPILOT_DIR="$PWD/data/applypilot" GEMINI_API_KEY=unused
echo "== $(date)" >> logs/discovery.log
exec ApplyPilot/.venv/bin/python -c "import sys; sys.path.insert(0, 'bridge'); import bridge as b; o = b.discover_feeds(); print(o['results'], o['waiting'], o['seconds'])" >> logs/discovery.log 2>&1
