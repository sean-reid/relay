#!/usr/bin/env bash
# The OS update skips inside 20 hours, pins the release, and reboots once per boot id.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_BOOT_ID_FILE=$T/boot_id RELAY_REBOOT_WAIT=0
echo boot-one >"$RELAY_BOOT_ID_FILE"

fake dnf <<'EOF'
[[ -f $T/dnf-fails ]] && exit 1
if [[ $1 == needs-restarting ]]; then
  [[ -f $T/reboot-needed ]] && exit 1
  exit 0
fi
exit 0
EOF
fake systemctl <<<'exit 0'

run() { "$WORKER_DIR/relay-update-os" >"$T/out" 2>&1; }
age_stamp() { echo $(($(date +%s) - $1)) >"$RELAY_STATE_DIR/os-update.stamp"; }
count() { grep -c -- "$1" "$CALLS" || true; }

run
check "the first run succeeds" test $? -eq 0
check "it upgrades security fixes on the default release" called "dnf upgrade --security -y --releasever=latest"
check "it upgrades docker, containerd, runc and the ssm agent" called "dnf upgrade -y --releasever=latest --setopt=timeout=30 --setopt=retries=2 docker containerd runc amazon-ssm-agent"
check "dnf gets its own timeout and retry limits" called "dnf upgrade --security -y --releasever=latest --setopt=timeout=30 --setopt=retries=2"
check "it writes a stamp" test -s "$RELAY_STATE_DIR/os-update.stamp"
check "it does not reboot when none is needed" not called "reboot"

: >"$CALLS"
run
check "a run inside 20 hours succeeds" test $? -eq 0
check "a run inside 20 hours calls nothing" test "$(count dnf)" -eq 0

age_stamp $((19 * 3600))
: >"$CALLS"
run
check "a stamp of 19 hours still skips" test "$(count dnf)" -eq 0

age_stamp $((21 * 3600))
param /relay/host/os_release 2023.6.20250115
: >"$CALLS"
run
check "a stamp of 21 hours runs again" called "dnf upgrade --security"
check "the pinned release is used" called "--releasever=2023.6.20250115"
check "the pinned release is used for the packages too" called "dnf upgrade -y --releasever=2023.6.20250115 --setopt=timeout=30 --setopt=retries=2 docker"

age_stamp $((21 * 3600))
param /relay/host/os_release 'latest; reboot'
: >"$CALLS"
run
check "a bad release name fails" test $? -ne 0
check "a bad release name runs no dnf upgrade" test "$(count 'dnf upgrade')" -eq 0
rm "$SSM/_relay_host_os_release"

age_stamp $((21 * 3600))
: >"$CALLS"
RELAY_DNF_BUDGET=20 run
check "a spent dnf budget stops before another transaction" test $? -ne 0
check "a spent dnf budget starts no upgrade" test "$(count 'dnf upgrade')" -eq 0

touch "$T/dnf-fails"
age_stamp $((21 * 3600))
before=$(cat "$RELAY_STATE_DIR/os-update.stamp")
run
check "a failed upgrade fails the unit" test $? -ne 0
check "a failed upgrade leaves the stamp alone" test "$(cat "$RELAY_STATE_DIR/os-update.stamp")" = "$before"
rm "$T/dnf-fails"

touch "$T/reboot-needed"
age_stamp $((21 * 3600))
: >"$CALLS"
run
check "a needed reboot is requested without blocking" called "systemctl reboot --no-block"
check "a needed reboot records the boot id" test "$(cat "$RELAY_STATE_DIR/os-update.reboot-boot-id")" = boot-one

age_stamp $((21 * 3600))
: >"$CALLS"
run
check "a second run on the same boot id still succeeds" test $? -eq 0
check "a second run on the same boot id does not reboot again" not called "reboot"

echo boot-two >"$RELAY_BOOT_ID_FILE"
age_stamp $((21 * 3600))
: >"$CALLS"
run
check "a new boot id may reboot once more" test "$(count 'systemctl reboot')" -eq 1

age_stamp 60
: >"$CALLS"
run
check "after the reboot the fresh stamp skips everything" test "$(count dnf)" -eq 0

finish
