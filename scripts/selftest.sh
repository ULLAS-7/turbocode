#!/usr/bin/env bash
# End-to-end self test: generate a 2-minute open-GOP file, transcode in parallel chunks,
# verify frame count, duration, lip sync and every join. Last line starts with PASS.
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"
exec "$PYTHON" scripts/selftest.py "$@"
