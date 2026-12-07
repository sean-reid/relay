#!/usr/bin/env bash
# The first-boot setup arms a power-off before anything else, cancels it only after every step has
# worked, and runs again at the next boot after a failure at any step.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

SCRIPT=$WORKER_DIR/../platform/first-boot.sh
RELEASE=0123456789abcdef0123456789abcdef01234567
VOLUME=vol-0abc123
export RELAY_FIRST_BOOT_ENV=$T/env RELAY_FIRST_BOOT_DONE=$T/var/done RELAY_FIRST_BOOT_SRC=$T/var/src
export RELAY_FIRST_BOOT_UNIT=$T/unit RELAY_FIRST_BOOT_SELF=/usr/local/sbin/relay-first-boot
printf 'RELAY_RELEASE=%s\nRELAY_DATA_VOLUME_ID=%s\n' "$RELEASE" "$VOLUME" >"$T/env"

fake shutdown <<'EOF'
exit 0
EOF
fake systemctl <<'EOF'
exit 0
EOF
fake dnf <<'EOF'
[[ ! -f $T/fail-dnf ]]
EOF
fake git <<'EOF'
case $3 in
  fetch) [[ ! -f $T/fail-fetch ]] ;;
  checkout)
    [[ -f $T/fail-checkout ]] && exit 1
    mkdir -p "$RELAY_FIRST_BOOT_SRC/infra/worker"
    {
      echo '#!/bin/bash'
      echo 'echo "bootstrap $RELAY_DATA_VOLUME_ID" >>"$CALLS"'
      echo '[[ ! -f $T/fail-bootstrap ]]'
    } >"$RELAY_FIRST_BOOT_SRC/infra/worker/bootstrap.sh"
    chmod +x "$RELAY_FIRST_BOOT_SRC/infra/worker/bootstrap.sh"
    ;;
  rev-parse) [[ -f $T/wrong-head ]] && echo deadbeef || echo "$RELAY_RELEASE" ;;
esac
EOF
export RELAY_RELEASE=$RELEASE

run() {
  : >"$CALLS"
  bash "$SCRIPT" 2>"$T/err"
}
first_call() { head -n1 "$CALLS"; }

run
check "a good run succeeds" test $? -eq 0
check "it arms the power-off before anything else" test "$(first_call)" = "shutdown -P +45"
check "it cancels the power-off" called 'shutdown -c'
check "it marks the setup done" test -e "$RELAY_FIRST_BOOT_DONE"
check "it passes the volume id to bootstrap.sh" called "bootstrap $VOLUME"
check "the power-off is cancelled after bootstrap.sh ran" test "$(grep -n 'bootstrap' "$CALLS" | head -1 | cut -d: -f1)" -lt "$(grep -n 'shutdown -c' "$CALLS" | cut -d: -f1)"

run
check "a finished setup does nothing at the next boot" test ! -s "$CALLS"

fails() {
  local what=$1 flag=$2
  rm -f "$RELAY_FIRST_BOOT_DONE"
  : >"$T/$flag"
  run
  local code=$?
  rm -f "$T/$flag"
  check "$what: it fails" test "$code" -ne 0
  check "$what: the power-off stays armed" not called "shutdown -c"
  check "$what: the power-off was armed first" test "$(first_call)" = "shutdown -P +45"
  check "$what: nothing is marked done" not test -e "$RELAY_FIRST_BOOT_DONE"
  check "$what: it says why on stderr" grep -q 'powers itself off 45 minutes' "$T/err"
  run
  check "$what: the next boot finishes the setup" test -e "$RELAY_FIRST_BOOT_DONE"
}

fails "dnf fails" fail-dnf
fails "the fetch fails" fail-fetch
fails "the checkout fails" fail-checkout
fails "the commit is not the release" wrong-head
fails "bootstrap.sh fails" fail-bootstrap

rm -f "$RELAY_FIRST_BOOT_DONE"
mkdir -p "$RELAY_FIRST_BOOT_SRC/half"
touch "$RELAY_FIRST_BOOT_SRC/half/file"
run
check "a half-made source tree is made again" test ! -e "$RELAY_FIRST_BOOT_SRC/half"
check "and the setup finishes" test -e "$RELAY_FIRST_BOOT_DONE"

rm -f "$RELAY_FIRST_BOOT_DONE"
printf 'RELAY_RELEASE=main\nRELAY_DATA_VOLUME_ID=%s\n' "$VOLUME" >"$T/env"
run
check "a release that is not a commit is refused" not test -e "$RELAY_FIRST_BOOT_DONE"
check "and nothing was installed" not called dnf
printf 'RELAY_RELEASE=%s\nRELAY_DATA_VOLUME_ID=%s\n' "$RELEASE" "$VOLUME" >"$T/env"

rm -f "$RELAY_FIRST_BOOT_DONE"
printf '#!/bin/bash\nexit 1\n' >"$FAKEBIN/touch"
chmod +x "$FAKEBIN/touch"
run
check "a mark that cannot be written re-arms the power-off" test "$(grep -c 'shutdown -P +45' "$CALLS")" -eq 2
rm -f "$FAKEBIN/touch"

UNIT=$WORKER_DIR/../platform/first-boot.service
check "the unit arms the power-off itself before the script, and ignores its failure" grep -qx 'ExecStartPre=-/usr/sbin/shutdown -P +45' "$UNIT"
check "the unit does not run once the setup is marked done" grep -qx 'ConditionPathExists=!/var/lib/relay/first-boot-done' "$UNIT"
check "the unit's marker is the one the script writes" grep -q 'first-boot-done' "$SCRIPT"
check "the unit sends its output to the console" grep -qx 'StandardOutput=journal+console' "$UNIT"
check "the unit runs the installed script" grep -qx 'ExecStart=/usr/local/sbin/relay-first-boot' "$UNIT"
check "the unit times out before the power-off" grep -qx 'TimeoutStartSec=44min' "$UNIT"
check "the unit is wanted at every boot" grep -qx 'WantedBy=multi-user.target' "$UNIT"
finish
