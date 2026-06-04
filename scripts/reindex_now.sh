#!/bin/bash
# =============================================================================
# scripts/reindex_now.sh
# Manually trigger a reindex without restarting the service.
# Run this after adding new Confluence pages you want indexed immediately.
# =============================================================================

API_BASE="${1:-http://localhost:8000}"
MODE="${2:-incremental}"   # "incremental" or "full"

echo "Triggering $MODE reindex at $API_BASE..."

if [ "$MODE" = "full" ]; then
    curl -s -X POST "$API_BASE/index/full" | python3 -m json.tool
else
    curl -s -X POST "$API_BASE/index/incremental" | python3 -m json.tool
fi

echo ""
echo "Reindex started in background. Checking status..."
sleep 3

curl -s "$API_BASE/status" | python3 -m json.tool
