#!/usr/bin/env bash
# The host sync installs changed files from a release tree and reloads systemd only for unit changes.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_SBIN=$T/sbin RELAY_LIBDIR=$T/lib RELAY_UNIT_DIR=$T/units RELAY_DROPIN_DIR=$T/dropin
TREE=$RELAY_DATA/current/infra/worker
mkdir -p "$(dirname "$TREE")"
cp -R "$WORKER_DIR" "$TREE"
rm -rf "$TREE/tests"
fake systemctl <<<'exit 0'

run() {
  : >"$CALLS"
  "$WORKER_DIR/relay-sync-host" >"$T/out" 2>&1
}
# shellcheck disable=SC2012
mode() { ls -l "$1" | cut -c1-10; }

run
check "a first sync succeeds" test $? -eq 0
check "scripts are installed executable" test "$(mode "$RELAY_SBIN/relay-after-stop")" = -rwxr-xr-x
check "the bootstrap is installed as relay-bootstrap" test -x "$RELAY_SBIN/relay-bootstrap"
check "the sync installs itself" test -x "$RELAY_SBIN/relay-sync-host"
check "the library is installed" test -f "$RELAY_LIBDIR/relay-host-lib.sh"
check "units are installed readable" test "$(mode "$RELAY_UNIT_DIR/relay-worker.service")" = -rw-r--r--
check "the docker drop-in is installed" test -f "$RELAY_DROPIN_DIR/relay.conf"
check "a first sync reloads systemd" called "systemctl daemon-reload"

run
check "a second sync installs nothing" not grep -q installed "$T/out"
check "a second sync does not reload" not called "daemon-reload"

printf '# changed\n' >>"$TREE/relay-after-stop"
run
check "a changed script is installed" grep -q "$RELAY_SBIN/relay-after-stop" "$T/out"
check "the installed script matches the release" cmp -s "$TREE/relay-after-stop" "$RELAY_SBIN/relay-after-stop"
check "a changed script needs no reload" not called "daemon-reload"

sed -i.bak 's/^RestartSec=60/RestartSec=90/' "$TREE/relay-worker.service"
rm -f "$TREE/relay-worker.service.bak"
run
check "a changed unit is installed" grep -q 'RestartSec=90' "$RELAY_UNIT_DIR/relay-worker.service"
check "a changed unit reloads systemd" called "systemctl daemon-reload"

rm "$TREE/relay-notify"
run
check "a release missing a script fails" test $? -ne 0

rm -rf "$RELAY_DATA/current"
run
check "no release tree is a quiet no-op" test $? -eq 0

finish
