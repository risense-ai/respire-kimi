#!/usr/bin/env bash
# Offline integration entry point; --store remains a zero-write compatibility option.
set -eu
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "${1:-}" != "" ] && [ "$1" != "--store" ]; then
  echo "usage: $0 [--store]" >&2
  exit 2
fi
cd "$ROOT"
"${PYTHON:-python3}" -B -m unittest discover -s tests -p 'test_*.py' -v
