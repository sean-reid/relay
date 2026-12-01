#!/usr/bin/env bash
# Runs every test_*.sh in this directory, one at a time.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
status=0
for test in test_*.sh; do
  printf '== %s\n' "$test"
  bash "$test" || status=1
done
exit "$status"
