#!/usr/bin/env bash
# Runs bash -n and shellcheck over every shell script under infra/worker.
set -euo pipefail
cd "$(dirname "$0")/.."

scripts=()
for file in * tests/*; do
  [[ -f $file ]] || continue
  case $file in *.service | *.timer | *.slice | *.conf | *.py) continue ;; esac
  scripts+=("$file")
done

scripts+=(../relay/first-boot.sh)

for file in "${scripts[@]}"; do
  bash -n "$file"
done
echo "bash -n: ${#scripts[@]} scripts"

if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -x -P SCRIPTDIR -s bash "${scripts[@]}"
  echo "shellcheck: clean"
else
  echo "shellcheck is not installed, skipped" >&2
fi
