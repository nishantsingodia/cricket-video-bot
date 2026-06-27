#!/usr/bin/env bash
# Cricket Video Bot — launch wrapper
# Usage: ./run.sh --match "..." --cricinfo-url "..." [options]
set -euo pipefail
cd "$(dirname "$0")"
source .venv/bin/activate
exec python3 -u main.py "$@"
