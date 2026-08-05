#!/usr/bin/env bash
set -Eeuo pipefail

# Backward-compatible name. The human-readable status command is agent_status.sh.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/agent_status.sh"
