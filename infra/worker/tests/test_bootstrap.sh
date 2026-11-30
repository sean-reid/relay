#!/usr/bin/env bash
# Bootstrap formats a blank data volume, adopts its own, and refuses anyone else's.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_DATA_DEVICE=$T/device RELAY_DEVICE_WAIT=0 RELAY_FSTAB=$T/fstab RELAY_DATA_MOUNT=$T/mnt
touch "$RELAY_DATA_DEVICE"

fake blkid <<'EOF'
[[ $* == *"-s TYPE"* ]] && cat "$T/fs-type" 2>/dev/null
[[ $* == *"-s LABEL"* ]] && cat "$T/fs-label" 2>/dev/null
exit 0
EOF
fake mkfs.ext4 <<<'exit 0'
fake systemctl <<<'exit 0'
fake mountpoint <<<'exit 0'

# shellcheck source=../bootstrap.sh
. "$WORKER_DIR/bootstrap.sh"
set +e

blank() { rm -f "$T/fs-type" "$T/fs-label"; }
volume() ( prepare_volume ) >/dev/null 2>&1

blank
volume
check "a blank volume is formatted with the data label" called "mkfs.ext4 -q -L relay-data $RELAY_DATA_DEVICE"

: >"$CALLS"
echo ext4 >"$T/fs-type"
echo relay-data >"$T/fs-label"
volume
check "a volume with the data label is adopted" test $? -eq 0
check "a volume with the data label is not formatted" not called mkfs

: >"$CALLS"
echo xfs >"$T/fs-type"
echo photos >"$T/fs-label"
volume
check "another filesystem is refused" test $? -ne 0
check "another filesystem is not formatted" not called mkfs

: >"$CALLS"
echo ext4 >"$T/fs-type"
rm -f "$T/fs-label"
volume
check "a filesystem with no label is refused" test $? -ne 0
check "a filesystem with no label is not formatted" not called mkfs

rm "$RELAY_DATA_DEVICE"
volume
check "a missing device fails" test $? -ne 0

mount_volume >/dev/null 2>&1
mount_volume >/dev/null 2>&1
check "the fstab entry is written once" test "$(grep -c 'LABEL=relay-data' "$RELAY_FSTAB")" -eq 1
check "the fstab entry does not block boot" grep -q 'nofail' "$RELAY_FSTAB"

finish
