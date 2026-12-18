#!/usr/bin/env bash
# Runs systemd-analyze verify over every unit; for a throwaway amazonlinux:2023 container with infra/worker mounted.
set -euo pipefail

SRC=${1:-/work}
UNIT_DIR=/etc/systemd/system

command -v systemd-analyze >/dev/null 2>&1 || dnf install -y -q systemd shadow-utils >/dev/null
id -u relay >/dev/null 2>&1 || useradd --system --no-create-home relay
getent group relay >/dev/null

units=()
for file in "$SRC"/relay-*.service "$SRC"/relay-*.timer "$SRC"/relay-*.slice; do
  cp "$file" "$UNIT_DIR/"
  units+=("$UNIT_DIR/${file##*/}")
done

# Stand-ins for the programs and units the files name but this container does not carry.
while IFS= read -r path; do
  [[ -e $path ]] && continue
  mkdir -p "$(dirname "$path")"
  printf '#!/bin/sh\n' >"$path"
  chmod +x "$path"
done < <(grep -h '^Exec' "${units[@]}" | sed -E 's/^Exec[A-Za-z]*=[-+@!:]*//' | awk '{ print $1 }' | sort -u)
for unit in docker.service chronyd.service; do
  [[ -e $UNIT_DIR/$unit || -e /usr/lib/systemd/system/$unit ]] ||
    printf '[Service]\nExecStart=/bin/true\n' >"$UNIT_DIR/$unit"
done

systemd-analyze --version | head -1
systemd-analyze verify "${units[@]}"
echo "systemd-analyze verify: ${#units[@]} units clean"
