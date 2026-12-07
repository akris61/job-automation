#!/usr/bin/env bash
# Stops the services start.sh started.
pkill -f "bridge/bridge.py serve"; pkill -f "n8n"; pkill -f "next start"; pkill -f "uv run app"
echo "Stopped."
