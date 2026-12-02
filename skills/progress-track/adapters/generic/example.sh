#!/bin/sh
# Generic adapter for any harness that can run shell commands.
# Invokes the progress-track engine at the workspace of the caller.
#
# Usage:
#   example.sh [workspace]   # defaults to the current directory
#
# Contract:
#   First action every session: load (or brief). This script runs load and
#   prints the record — the agent then works one checkpoint at a time.

set -eu

WORKSPACE="${1:-.}"
SCRIPT="$(cd "$(dirname "$0")" && pwd)"
PLUGIN="$SCRIPT/../../checkpoint.py"

# Prefer python3, fall back to python (engine is stdlib-only).
if command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
elif command -v python >/dev/null 2>&1; then
    PYTHON=python
else
    echo "progress-track: python3 or python is required" >&2
    exit 1
fi

"$PYTHON" "$PLUGIN" load --workspace "$WORKSPACE"
