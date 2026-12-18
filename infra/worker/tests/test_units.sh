#!/usr/bin/env bash
# Unit file properties the fake-command tests cannot see.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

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
check "the worker is stopped with SIGINT, which drains the attempt" grep -qx 'KillSignal=SIGINT' relay-worker.service
check "only status 10 is a success" grep -qx 'SuccessExitStatus=10' relay-worker.service
check "only statuses 2 and 10 are never restarted" grep -qx 'RestartPreventExitStatus=2 10' relay-worker.service
check "statuses 3 and 11 restart the worker even when they count as clean" grep -qx 'RestartForceExitStatus=3 11' relay-worker.service
check "the worker notifies on failure" grep -qx 'OnFailure=relay-notify@%n.service' relay-worker.service
check "the secrets unit notifies on failure" grep -qx 'OnFailure=relay-notify@%n.service' relay-fetch-secrets.service
check "the beat runs only while the worker is active" grep -qx 'ExecCondition=/usr/bin/systemctl is-active --quiet relay-worker.service' relay-beat.service
check "a lock held for 30 minutes does not exhaust the start limit" test \
  "$(($(sed -n 's/^RestartSec=//p' relay-worker.service) * $(sed -n 's/^StartLimitBurst=//p' relay-worker.service)))" -ge 1800
check "the failsafe has a timer" test -f relay-failsafe.timer
check "the prune orders itself after the host sync" grep -qE '^After=.*\brelay-sync-host.service\b' relay-disk-prune.service
check "the worker's sandboxes join the sandbox slice" grep -qx 'Environment=RELAY_SANDBOX_CGROUP_PARENT=relay-sandboxes.slice' relay-worker.service
check "the worker is protected from the OOM killer" grep -qx 'OOMScoreAdjust=-900' relay-worker.service
check "the loop outweighs the sandboxes under CPU contention" test "$(sed -n 's/^CPUWeight=//p' relay-worker.service)" -gt "$(sed -n 's/^CPUWeight=//p' relay-sandboxes.slice)"
check "the worker starts after the sandbox slice exists" grep -qE '^After=.*\brelay-sandboxes.slice\b' relay-worker.service
check "the worker wants the sandbox slice" grep -qE '^Wants=.*\brelay-sandboxes.slice\b' relay-worker.service
check "the sandbox slice is a slice unit that allows no swap" grep -qx 'MemorySwapMax=0' relay-sandboxes.slice
check "the metadata block runs after Docker and again when it restarts" grep -qx 'PartOf=docker.service' relay-imds-block.service
check "the metadata block is enabled by bootstrap" grep -q 'relay-imds-block.service' bootstrap.sh
check "the metadata block is installed by the host sync" grep -q 'relay-imds-block)' relay-sync-host

# Runs the worker's ExecStartPre lines in order, with the scripts under test, and stops at the
# first failure the way systemd does; the loop starts only when every one succeeded.
fake chronyc <<<'exit 0'
fake iptables <<'EOF2'
[[ -f $T/no-chain ]] && exit 1
case $1 in
  -C) [[ -f $T/rule ]] ;;
  -I) echo "$*" >>"$T/rule" ;;
esac
EOF2
start_worker() {
  local line cmd
  while IFS= read -r line; do
    cmd=${line#*=}
    optional=false
    [[ $cmd == -* ]] && optional=true && cmd=${cmd#-}
    cmd=${cmd#+}
    cmd=${cmd/\/usr\/local\/sbin\//$WORKER_DIR\/}
    cmd=${cmd/\/usr\/bin\/chronyc/chronyc}
    cmd=${cmd//\/data\/relay\/tmp/$T\/tmp}
    # shellcheck disable=SC2086
    $cmd || $optional || return 1
  done < <(grep '^ExecStartPre=' relay-worker.service)
  touch "$T/loop-started"
}

check "the worker's temp files go on the data volume" grep -qx 'Environment=TMPDIR=/data/relay/tmp' relay-worker.service
check "the image pull's temp files go on the data volume" grep -qx 'Environment=TMPDIR=/data/relay/tmp' relay-update-code.service
check "the update creates the temp directory before pulling" grep -qx 'ExecStartPre=/usr/bin/install -d -m 0700 /data/relay/tmp' relay-update-code.service
check "the worker creates the temp directory as itself" grep -qx 'ExecStartPre=/usr/bin/install -d -m 0700 /data/relay/tmp' relay-worker.service
check "the worker empties the temp directory as root, and starts if that fails" grep -qx 'ExecStartPre=-+/usr/bin/find /data/relay/tmp -mindepth 1 -delete' relay-worker.service
check "the temp directory exists before it is emptied" test \
  "$(grep -n 'install -d -m 0700 /data/relay/tmp' relay-worker.service | cut -d: -f1)" -lt "$(grep -n 'find /data/relay/tmp' relay-worker.service | cut -d: -f1)"
check "bootstrap creates the temp directory for the service user" grep -qF "work\" \"\$relay/tmp\"" bootstrap.sh
check "the worker orders itself after the metadata block" grep -qE '^After=.*\brelay-imds-block.service\b' relay-worker.service
check "the worker wants the metadata block" grep -qE '^Wants=.*\brelay-imds-block.service\b' relay-worker.service
check "the worker runs the rule script as root before the loop" grep -qx 'ExecStartPre=+/usr/local/sbin/relay-imds-block' relay-worker.service
check "the rule script runs before the clock wait" test \
  "$(grep -n 'relay-imds-block$' relay-worker.service | cut -d: -f1)" -lt "$(grep -n 'chronyc' relay-worker.service | cut -d: -f1)"
mkdir -p "$T/tmp/relay-old-1" && : >"$T/tmp/relay-old-1/leftover" && chmod 0755 "$T/tmp"
start_worker
check "the loop starts when the rule goes in" test -f "$T/loop-started"
check "the rule is in place when the loop starts" grep -q -- '-d 169.254.169.254 -j DROP' "$T/rule"
check "the loop's temp directory is emptied at start" test -z "$(ls -A "$T/tmp")"
check "the loop's temp directory itself is kept" test -d "$T/tmp"
rm -f "$T/loop-started" "$T/rule"
touch "$T/no-chain"
start_worker
check "a failing rule script fails the start" test $? -ne 0
check "a failing rule script keeps the loop from starting" test ! -f "$T/loop-started"

finish
