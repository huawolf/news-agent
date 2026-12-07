#!/usr/bin/env bash
# Restart both the local web service and the report-processing worker.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

if ! command -v uv >/dev/null 2>&1; then
    if [[ -x "$HOME/.local/bin/uv" ]]; then
        export PATH="$HOME/.local/bin:$PATH"
    else
        echo "uv is required to restart the services."
        exit 1
    fi
fi

uv run --no-sync python -m src.main service restart
uv run --no-sync python -m src.main service health
