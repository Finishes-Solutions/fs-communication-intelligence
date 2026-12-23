#!/usr/bin/env bash
# Keep one MCP server (the search app) running all the time, so an AI tool's first
# call after a quiet spell does not wait for a server to start (Matthew, 2026-12-23).
# Run as svc_automation@ (Cloud Shell or a Mac with the Azure CLI). Safe to re-run.
#
#   bash scripts/azure/13-mcp-always-on.sh             # keep one always on
#   REMOVE=1 bash scripts/azure/13-mcp-always-on.sh    # back to starting on demand
#
# Cost: one 2 GB instance is billed around the clock at the lower "always ready"
# rate, about $20 a month at list price when idle. More servers still start by
# themselves when many calls arrive at once, and those can still start slowly.
# Nothing else changes: same address, sign-in, access rules and tools.
set -euo pipefail
source "$(dirname "$0")/common.sh"

if [ "${REMOVE:-0}" = "1" ]; then
  az functionapp scale config always-ready delete -g "$RG" -n "$SRCH_APP" \
    --setting-names http --only-show-errors >/dev/null
else
  az functionapp scale config always-ready set -g "$RG" -n "$SRCH_APP" \
    --settings http=1 --only-show-errors >/dev/null
fi
echo "Always ready on $SRCH_APP:"
az functionapp scale config show -g "$RG" -n "$SRCH_APP" --query alwaysReady -o json
