#!/usr/bin/env bash
# Isolated Claude session for incident diagnosis: InfraLens tools only.
set -euo pipefail
cd "$HOME/infralens-oncall"
exec claude --strict-mcp-config --mcp-config .mcp.json --tools "" \
  --allowedTools "mcp__infralens__*" "$@"
