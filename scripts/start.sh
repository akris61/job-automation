#!/usr/bin/env bash
# Starts every local service detached (idempotent): n8n 5678, Resume Matcher 8001 + 3000, bridge 8002. Logs in logs/.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
N8N_VERSION="${N8N_VERSION:-2.35.7}"
mkdir -p "$ROOT/logs"
up() { curl -s -m 3 -o /dev/null "http://127.0.0.1:$1"; }
run() { nohup "$@" >>"$LOG" 2>&1 </dev/null & disown; }

# Secrets: .env (setup.sh writes it), or on a Mac the login Keychain (service "job-automation") if .env lacks them.
[ -f "$ROOT/.env" ] && { set -a; . "$ROOT/.env"; set +a; }
[ -f "$ROOT/.env.local" ] && { set -a; . "$ROOT/.env.local"; set +a; }
for k in GEMINI_API_KEY BRIDGE_TOKEN APPLYPILOT_WEBHOOK_TOKEN; do
  if [ -z "${!k:-}" ] && command -v security >/dev/null; then
    v="$(security find-generic-password -s job-automation -a "$k" -w 2>/dev/null)" && export "$k=$v" && export APPLYPILOT_KEYCHAIN_SERVICE=job-automation
  fi
  [ -n "${!k:-}" ] || { echo "Missing $k: run scripts/setup.sh or add it to .env" >&2; exit 1; }
  export "$k"
done
umask 077
# Snapshots left by a killed run hold everything typed into forms, including the password.
pgrep -f "[-]m applypilot apply" >/dev/null || rm -rf "$ROOT"/data/applypilot/apply-workers/worker-*/.playwright-mcp 2>/dev/null

MODEL="${GEMINI_MODEL:-gemini-3.1-flash-lite}"
RM_PORT="${RESUME_MATCHER_PORT:-8001}"  # not 8000, which other tools often hold

if ! up "$RM_PORT/api/v1/health"; then
  LOG="$ROOT/logs/resume-matcher.log"; echo "Starting Resume Matcher API on $RM_PORT"
  ( cd "$ROOT/Resume-Matcher/apps/backend" && HOST=127.0.0.1 PORT=$RM_PORT LLM_PROVIDER=gemini \
    LLM_MODEL="gemini/$MODEL" LLM_API_KEY="$GEMINI_API_KEY" run uv run app )
fi
# Resume Matcher renders PDFs through its web app. The first run builds it (a few minutes).
if ! up 3000; then
  LOG="$ROOT/logs/resume-matcher-web.log"; echo "Starting Resume Matcher web app on 3000"
  ( cd "$ROOT/Resume-Matcher/apps/frontend" && export BACKEND_ORIGIN="http://127.0.0.1:$RM_PORT" NEXT_TELEMETRY_DISABLED=1 &&
    { [ -d .next ] || npm run build >>"$LOG" 2>&1; } && run npm run start )
fi
if ! up 5678/healthz; then
  LOG="$ROOT/logs/n8n.log"; echo "Starting n8n on 5678 (http://localhost:5678)"
  export N8N_LISTEN_ADDRESS=127.0.0.1
  # n8n's sqlite module needs Node 22.
  NODE22="$(ls -d "$HOME"/.nvm/versions/node/v22* 2>/dev/null | tail -1)"
  [ -n "$NODE22" ] && export PATH="$NODE22/bin:$PATH"
  if command -v n8n >/dev/null; then ( cd "$HOME" && run n8n )
  else ( cd "$HOME" && run npx -y "n8n@$N8N_VERSION" ); fi
fi
if ! up 8002/health; then
  LOG="$ROOT/logs/bridge.log"; echo "Starting bridge on 8002"
  export APPLYPILOT_DIR="${APPLYPILOT_DIR:-$ROOT/data/applypilot}"
  export APPLYPILOT_WEBHOOK_URL="http://127.0.0.1:5678/webhook/applypilot-submitted"
  export LLM_MODEL="$MODEL" LLM_MODEL_QUALITY="${GEMINI_MODEL_QUALITY:-$MODEL}"
  ( cd "$ROOT" && run "$ROOT/ApplyPilot/.venv/bin/python" bridge/bridge.py serve )
fi
echo "Started. Logs: $ROOT/logs/   Check: scripts/status.sh"
