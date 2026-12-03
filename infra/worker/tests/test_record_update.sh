#!/usr/bin/env bash
# The update units leave their result where the worker reads it, whatever way they ended.
# shellcheck disable=SC2012
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

RELAY_GROUP=relaygrp
export RELAY_GROUP

# A non-root test cannot chown, so the fake logs the owner and group asked for and drops them.
fake install <<'EOF2'
args=()
while (($#)); do
  case $1 in
    -o | -g) shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
exec /usr/bin/install "${args[@]}"
EOF2

record() {
  env "$@" "$WORKER_DIR/relay-record-update" "$KIND" 2>"$T/err"
}
result() { cat "$RELAY_RUN_DIR/update-$KIND.result"; }

KIND=os
record SERVICE_RESULT=success
check "a successful os update is recorded ok" test "$(result)" = ok
check "the result is private to the owner and the relay group" test "$(ls -l "$RELAY_RUN_DIR/update-os.result" | cut -c1-10)" = -rw-r-----
check "the file is created for root and the relay group, private to them, before any text" called "install -m 0640 -o root -g relaygrp /dev/null $RELAY_RUN_DIR/update-os.result.new"
check "the run directory is made for root and the relay group" called "install -d -m 0750 -o root -g relaygrp $RELAY_RUN_DIR"
check "the run directory is closed to others" test "$(ls -ld "$RELAY_RUN_DIR" | cut -c1-10)" = drwxr-x---
for ended in exit-code timeout signal core-dump watchdog; do
  record SERVICE_RESULT=$ended
  check "an os update that ended as $ended is recorded failed" test "$(result)" = failed
done
record SERVICE_RESULT=success
check "a later success replaces the failure" test "$(result)" = ok
check "nothing is left beside the result" test "$(ls "$RELAY_RUN_DIR" | wc -l | tr -d ' ')" = 1

KIND=code
record SERVICE_RESULT=exit-code
check "a failed code update is recorded failed" test "$(result)" = failed
check "the os result is kept" test "$(cat "$RELAY_RUN_DIR/update-os.result")" = ok

rm -f "$RELAY_RUN_DIR/update-code.result"
record
check "a hand run outside systemd records nothing" test ! -e "$RELAY_RUN_DIR/update-code.result"

KIND=network
record SERVICE_RESULT=success
check "an unknown kind never fails the unit" test $? -eq 0
check "an unknown kind records nothing" test ! -e "$RELAY_RUN_DIR/update-network.result"

KIND=os
record SERVICE_RESULT=exit-code RELAY_RUN_DIR="$T/gone/run"
check "the run directory is made when the secrets unit never made it" test "$(cat "$T/gone/run/update-os.result")" = failed

: >"$T/blocker"
record SERVICE_RESULT=exit-code RELAY_RUN_DIR="$T/blocker/run"
check "a result that cannot be written does not fail the unit" test $? -eq 0
check "a result that cannot be written is told" grep -q "cannot record the os update result" "$T/err"

check "the os unit records its result as root and cannot be failed by it" grep -qx 'ExecStopPost=-+/usr/local/sbin/relay-record-update os' "$WORKER_DIR/relay-update-os.service"
check "the code unit records its result as root and cannot be failed by it" grep -qx 'ExecStopPost=-+/usr/local/sbin/relay-record-update code' "$WORKER_DIR/relay-update-code.service"
check "the sync installs the script" grep -q 'relay-record-update' "$WORKER_DIR/relay-sync-host"

finish
