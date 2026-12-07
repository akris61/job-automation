#!/usr/bin/env bash
# One-time setup. Safe to run again: it skips what is already done.
#   scripts/setup.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
APPLYPILOT_REPO=https://github.com/ibarrajo/ApplyPilot.git
APPLYPILOT_COMMIT=e77ec117fa5a9fdbbb1879ace8c780a2ca6378e5
RESUME_MATCHER_REPO=https://github.com/srbhr/Resume-Matcher.git
RESUME_MATCHER_COMMIT=959e4587dab33d7ff849d822b8182e11e7669dfc

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
need() { command -v "$1" >/dev/null || { echo "Missing: $1. $2" >&2; MISSING=1; }; }

say "Checking requirements"
MISSING=0
need git  "Install git."
need curl "Install curl."
need uv   "Install: curl -LsSf https://astral.sh/uv/install.sh | sh"
need node "Install Node.js 22 (https://nodejs.org or: nvm install 22)."
need npm  "Comes with Node.js."
[ "$MISSING" = 0 ] || { echo "Install the tools above, then run this again." >&2; exit 1; }
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
[ "$NODE_MAJOR" -ge 20 ] || { echo "Node $NODE_MAJOR is too old: install Node 22." >&2; exit 1; }
command -v pdflatex >/dev/null || echo "Optional: pdflatex not found (only needed for LaTeX resume templates; macOS: brew install --cask basictex)."

say "ApplyPilot (pinned) + this project's patch"
if [ ! -d ApplyPilot/.git ]; then
  git clone "$APPLYPILOT_REPO" ApplyPilot
  git -C ApplyPilot checkout -q -b local/n8n-webhook "$APPLYPILOT_COMMIT"
  git -C ApplyPilot apply "$ROOT/patches/applypilot.patch"
else echo "ApplyPilot/ exists, skipping clone."; fi
[ -x ApplyPilot/.venv/bin/python ] || uv venv --python 3.12 ApplyPilot/.venv
uv pip install --python ApplyPilot/.venv/bin/python -q -e "ApplyPilot[dev]" uvicorn starlette
ApplyPilot/.venv/bin/python -m playwright install chromium

say "Resume Matcher (pinned)"
if [ ! -d Resume-Matcher/.git ]; then
  git clone "$RESUME_MATCHER_REPO" Resume-Matcher
  git -C Resume-Matcher checkout -q "$RESUME_MATCHER_COMMIT"
else echo "Resume-Matcher/ exists, skipping clone."; fi
( cd Resume-Matcher/apps/backend && uv sync -q )
( cd Resume-Matcher/apps/frontend && npm ci --no-audit --no-fund --loglevel=error )

say "Your config"
for f in applicant candidate settings resumes; do
  [ -f "config/$f.yaml" ] || { cp "config/$f.example.yaml" "config/$f.yaml"; echo "Created config/$f.yaml: edit it with your details."; }
done
mkdir -p data/applypilot logs resumes/software-engineering
chmod 700 data logs resumes

say "Secrets (.env)"
touch .env; chmod 600 .env
grep -q '^GEMINI_API_KEY=.' .env || {
  printf 'Gemini API key (free at https://aistudio.google.com/apikey): '; read -rs KEY; echo
  echo "GEMINI_API_KEY=$KEY" >> .env; }
grep -q '^BRIDGE_TOKEN=' .env || echo "BRIDGE_TOKEN=$(openssl rand -hex 24)" >> .env
grep -q '^APPLYPILOT_WEBHOOK_TOKEN=' .env || echo "APPLYPILOT_WEBHOOK_TOKEN=$(openssl rand -hex 24)" >> .env
grep -q '^GEMINI_MODEL=' .env || echo "GEMINI_MODEL=gemini-3.1-flash-lite" >> .env

say "Done"
cat <<MSG
Next:
  1. Edit config/applicant.yaml and config/candidate.yaml (your answers and facts).
  2. Put your resume at resumes/software-engineering/base.pdf and point config/resumes.yaml at it.
  3. APPLYPILOT_DIR=data/applypilot ApplyPilot/.venv/bin/applypilot init      (your name, email, phone, links)
  4. scripts/start.sh, then open http://localhost:5678 and import workflows/*.json (see README).
MSG
