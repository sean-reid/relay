#!/usr/bin/env bash
# Unit file properties the fake-command tests cannot see.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

cd "$WORKER_DIR" || exit 1

# A unit that runs as an unprivileged user needs the + prefix on any Exec line whose script
# powers the machine off or creates systemd units.
# shellcheck disable=SC2329
needs_root() {
  local unit=$1 line path script
  grep -q '^User=' "$unit" || return 0
  while IFS= read -r line; do
    path=${line#*=}
    case $path in +*) continue ;; esac
    path=${path%% *}
    script=$WORKER_DIR/${path##*/}
    [[ -f $script ]] || continue
    if grep -qE 'systemctl poweroff|systemd-run' "$script"; then
      printf '%s: %s runs unprivileged\n' "$unit" "$path"
      return 1
    fi
  done < <(grep -E '^Exec(Start|StartPre|StartPost|Stop|StopPost)=' "$unit")
}

for unit in relay-*.service; do
  check "$unit keeps privileged scripts privileged" needs_root "$unit"
done

check "the worker's ExecStopPost runs as root" grep -qx 'ExecStopPost=+/usr/local/sbin/relay-after-stop' relay-worker.service
check "the worker notifies on failure" grep -qx 'OnFailure=relay-notify@%n.service' relay-worker.service
check "the secrets unit notifies on failure" grep -qx 'OnFailure=relay-notify@%n.service' relay-fetch-secrets.service
check "the beat runs only while the worker is active" grep -qx 'ExecCondition=/usr/bin/systemctl is-active --quiet relay-worker.service' relay-beat.service
check "a lock held for 30 minutes does not exhaust the start limit" test \
  "$(($(sed -n 's/^RestartSec=//p' relay-worker.service) * $(sed -n 's/^StartLimitBurst=//p' relay-worker.service)))" -ge 1800
check "the failsafe has a timer" test -f relay-failsafe.timer
check "the metadata block runs after Docker and again when it restarts" grep -qx 'PartOf=docker.service' relay-imds-block.service
check "the metadata block is enabled by bootstrap" grep -q 'relay-imds-block.service' bootstrap.sh
check "the metadata block is installed by the host sync" grep -q 'relay-imds-block)' relay-sync-host

finish
