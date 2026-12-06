#!/usr/bin/env bash
# Build the C++ scanner and hasher: starkclean/_native.abi3.so (stable ABI, Python >= 3.12).
# Needs g++ (or clang++) and the Python headers:  sudo apt install g++ python3-dev
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CXX="${CXX:-g++}"
INC="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["include"])')"
"$CXX" -O2 -std=c++17 -shared -fPIC -pthread -Wall -Wextra -Wno-missing-field-initializers \
    -fvisibility=hidden -I"$INC" \
    "$ROOT/native/walker.cpp" "$ROOT/native/hasher.cpp" -o "$ROOT/starkclean/_native.abi3.so"
echo "$ROOT/starkclean/_native.abi3.so"
