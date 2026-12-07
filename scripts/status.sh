#!/usr/bin/env bash
# Shows which local services answer.
check() { curl -s -m 3 -o /dev/null "http://127.0.0.1:$2" && echo "  up    $1 (http://localhost:${2%%/*})" || echo "  DOWN  $1 (see logs/)"; }
check "n8n             " 5678/healthz
check "Resume Matcher  " "${RESUME_MATCHER_PORT:-8001}/api/v1/health"
check "Resume web app  " 3000
check "Bridge          " 8002/health
