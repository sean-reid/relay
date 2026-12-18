#!/usr/bin/env bash
# The host sync installs changed files from a release tree and reloads systemd only for unit changes.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_DATA_MOUNT=$T/mnt RELAY_SBIN=$T/sbin RELAY_LIBDIR=$T/lib RELAY_UNIT_DIR=$T/units RELAY_DROPIN_DIR=$T/dropin RELAY_SLICE_DROPIN_DIR=$T/slice.d RELAY_MEMINFO=$T/meminfo
printf 'MemTotal:       8000000 kB\n' >"$T/meminfo"
TREE=$RELAY_DATA/current/infra/worker
mkdir -p "$(dirname "$TREE")"
cp -R "$WORKER_DIR" "$TREE"
rm -rf "$TREE/tests"
fake systemctl <<'EOF2'
case $1 in
  is-enabled) [[ -f $T/enabled-$3 ]]; exit ;;
  enable) touch "$T/enabled-$3" ;;
esac
exit 0
EOF2
fake docker <<'EOF2'
echo "${DRIVER:-systemd}"
EOF2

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
check "the sandbox slice is installed" test -f "$RELAY_UNIT_DIR/relay-sandboxes.slice"
check "the slice's memory is the machine's less the reserve" grep -qx 'MemoryMax=6272M' "$RELAY_SLICE_DROPIN_DIR/memory.conf"
check "a first sync enables and starts the metrics timer" called "systemctl enable --now relay-metrics.timer"
check "a first sync enables the beat timer too" called "systemctl enable --now relay-beat.timer"
run
check "a second sync does not enable the metrics timer again" not called "systemctl enable"

mkdir -p "$RELAY_UNIT_DIR"
printf '[Timer]\n' >"$RELAY_UNIT_DIR/relay-disk-prune.timer"
run
check "a retired timer is disabled and stopped" called "systemctl disable --now relay-disk-prune.timer"
check "a retired timer's file is removed" test ! -e "$RELAY_UNIT_DIR/relay-disk-prune.timer"
check "removing a retired timer reloads systemd" called "systemctl daemon-reload"

run
check "a second sync installs nothing" not grep -q installed "$T/out"
check "a second sync does not reload" not called "daemon-reload"

printf 'MemTotal:       4000000 kB\n' >"$T/meminfo"
run
check "a smaller machine gets a smaller slice" grep -qx 'MemoryMax=2366M' "$RELAY_SLICE_DROPIN_DIR/memory.conf"
check "a changed slice limit reloads systemd" called "daemon-reload"

DRIVER=cgroupfs run
check "a cgroupfs docker fails the sync" test $? -ne 0
check "a cgroupfs docker is named in the log" grep -q 'cgroupfs cgroup driver' "$T/out"
run
check "a systemd docker passes the sync" test $? -eq 0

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

DEV=$T/dev-data
touch "$DEV"
fake findmnt <<'EOF2'
[[ -f $T/mounted ]] || exit 1
if [[ $* == *FSTYPE* ]]; then cat "$T/mount-type"; else echo "$T/dev-data"; fi
EOF2
fake blockdev <<'EOF2'
cat "$T/device-bytes"
EOF2
fake dumpe2fs <<'EOF2'
[[ -f $T/dumpe2fs-fails ]] && exit 1
printf 'Block count:              %s\nBlock size:               4096\n' "$(cat "$T/fs-blocks")"
EOF2
fake resize2fs <<<'exit 0'
grow() {
  : >"$CALLS"
  ( . "$WORKER_DIR/relay-sync-host"; grow_data ) >"$T/out" 2>&1
}
blocks_of() { echo $(($1 * 1024 * 1024 * 1024 / 4096)); }

: >"$T/mounted"
echo ext4 >"$T/mount-type"
echo $((100 * 1024 * 1024 * 1024)) >"$T/device-bytes"
blocks_of 64 >"$T/fs-blocks"
grow
check "a larger device grows the filesystem" called "resize2fs $DEV"
blocks_of 100 >"$T/fs-blocks"
grow
check "a filesystem that fills the device is left alone" not called resize2fs
check "a filesystem that fills the device logs nothing" test ! -s "$T/out"
echo xfs >"$T/mount-type"
blocks_of 64 >"$T/fs-blocks"
grow
check "another filesystem type is left alone" not called resize2fs
echo ext4 >"$T/mount-type"
rm "$T/mounted"
grow
check "an unmounted volume is left alone" not called resize2fs
: >"$T/mounted"
: >"$T/dumpe2fs-fails"
grow
check "an unreadable filesystem is not resized" not called resize2fs
rm "$T/dumpe2fs-fails"

blocks_of 64 >"$T/fs-blocks"
fake findmnt <<'EOF2'
[[ -f $T/mounted ]] || exit 1
if [[ $* == *FSTYPE* ]]; then
  [[ -f $T/fstype-fails ]] && exit 1
  cat "$T/mount-type"
else
  echo "$T/dev-data"
fi
EOF2
fake blockdev <<'EOF2'
[[ -f $T/blockdev-fails ]] && exit 1
cat "$T/device-bytes"
EOF2
fake resize2fs <<'EOF2'
[[ -f $T/resize-fails ]] && exit 1
exit 0
EOF2

mkdir -p "$(dirname "$TREE")"
cp -R "$WORKER_DIR" "$TREE"
rm -rf "$TREE/tests"

failed_grow() {
  local what=$1 flag=$2
  : >"$T/$flag"
  rm -f "$RELAY_SBIN/relay-notify"
  run
  local rc=$?
  rm -f "$T/$flag"
  check "$what makes the sync exit non-zero" test $rc -ne 0
  check "$what is named in the log" grep -q "the data filesystem was not grown" "$T/out"
  check "$what still installs the files" test -x "$RELAY_SBIN/relay-notify"
}
failed_grow "a failed resize2fs" resize-fails
failed_grow "a failed blockdev" blockdev-fails
failed_grow "a failed findmnt" fstype-fails

rm -f "$RELAY_SBIN/relay-notify"
run
check "a successful grow exits zero" test $? -eq 0
check "a successful grow installs the files" test -x "$RELAY_SBIN/relay-notify"

finish
