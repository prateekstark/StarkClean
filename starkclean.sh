#!/usr/bin/env bash
# Run StarkClean straight from the source folder.
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
exec env PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m starkclean "$@"
