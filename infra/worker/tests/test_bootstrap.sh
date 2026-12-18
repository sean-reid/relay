#!/usr/bin/env bash
# Bootstrap finds the volume by id, formats only a clean one, and merges Docker's config.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_BY_ID_DIR=$T/byid RELAY_DEVICE_WAIT=0 RELAY_FSTAB=$T/fstab RELAY_DATA_MOUNT=$T/mnt
export RELAY_DOCKER_CONFIG=$T/docker/daemon.json
mkdir -p "$RELAY_BY_ID_DIR"
DEVICE=$RELAY_BY_ID_DIR/nvme-Amazon_Elastic_Block_Store_vol0abc123

fake blkid <<'EOF'
[[ -f $T/blkid-rc ]] && exit "$(cat "$T/blkid-rc")"
[[ -f $T/fs-type ]] || exit 2
[[ $* == *"-s TYPE"* ]] && cat "$T/fs-type"
[[ $* == *"-s LABEL"* ]] && cat "$T/fs-label" 2>/dev/null
exit 0
EOF
fake lsblk <<'EOF'
if [[ $* == *"-o NAME"* ]]; then
  if [[ -f $T/lsblk-names ]]; then cat "$T/lsblk-names"; else echo nvme1n1; fi
else
  [[ -f $T/lsblk-mounts ]] && cat "$T/lsblk-mounts"
  exit 0
fi
EOF
fake wipefs <<'EOF'
[[ -f $T/wipefs-rc ]] && exit "$(cat "$T/wipefs-rc")"
[[ -f $T/wipefs-out ]] && cat "$T/wipefs-out"
exit 0
EOF
fake mkfs.ext4 <<<'exit 0'
fake systemctl <<<'exit 0'
fake mountpoint <<<'exit 0'

# shellcheck source=../bootstrap.sh
. "$WORKER_DIR/bootstrap.sh"
set +e

reset() {
  rm -f "$T"/fs-type "$T"/fs-label "$T"/blkid-rc "$T"/lsblk-names "$T"/lsblk-mounts "$T"/wipefs-rc "$T"/wipefs-out
  : >"$CALLS"
}
volume() ( find_device && prepare_volume ) >"$T/out" 2>&1

RELAY_DATA_VOLUME_ID='' volume
check "no volume id fails" test $? -ne 0
check "no volume id says what to set" grep -q RELAY_DATA_VOLUME_ID "$T/out"
RELAY_DATA_VOLUME_ID='vol-0abc123;x' volume
check "a malformed volume id fails" test $? -ne 0
export RELAY_DATA_VOLUME_ID=vol-0abc123
volume
check "a volume that has not appeared fails" test $? -ne 0
check "a missing volume names its path" grep -q "nvme-Amazon_Elastic_Block_Store_vol0abc123" "$T/out"
touch "$DEVICE"

reset
volume
check "a clean volume is formatted" test $? -eq 0
check "a clean volume gets the data label" called "mkfs.ext4 -q -L relay-data $DEVICE"

reset
echo ext4 >"$T/fs-type"
echo relay-data >"$T/fs-label"
volume
check "a volume with the data label is adopted" test $? -eq 0
check "a volume with the data label is not formatted" not called mkfs
echo /data >"$T/lsblk-mounts"
volume
check "an adopted volume that is mounted is still adopted" test $? -eq 0

refused() {
  local what=$1
  volume
  check "$what is refused" test $? -ne 0
  check "$what is not formatted" not called mkfs
}

reset
echo xfs >"$T/fs-type"
echo photos >"$T/fs-label"
refused "another filesystem"

reset
echo ext4 >"$T/fs-type"
refused "a filesystem with no label"

reset
printf 'DEVICE OFFSET TYPE UUID LABEL\nnvme1n1 0x200 gpt\n' >"$T/wipefs-out"
refused "a partition table"

reset
printf 'DEVICE OFFSET TYPE\nnvme1n1 0x438 linux_raid_member\n' >"$T/wipefs-out"
refused "a raid signature"

reset
echo 1 >"$T/wipefs-rc"
refused "a failed wipefs"

reset
echo 4 >"$T/blkid-rc"
refused "a failed blkid"

reset
printf 'nvme1n1\nnvme1n1p1\n' >"$T/lsblk-names"
refused "a disk with a partition"

reset
printf 'nvme1n1\nnvme1n1p1\n' >"$T/lsblk-names"
printf '\n/mnt/other\n' >"$T/lsblk-mounts"
refused "a disk with a mounted partition"

reset
echo /mnt/other >"$T/lsblk-mounts"
refused "a mounted disk"

reset
printf '\n/\n' >"$T/lsblk-mounts"
refused "the root disk"
check "the root disk refusal says so" grep -q "root filesystem" "$T/out"

mount_volume >/dev/null 2>&1
mount_volume >/dev/null 2>&1
check "the fstab entry is written once" test "$(grep -c 'LABEL=relay-data' "$RELAY_FSTAB")" -eq 1
check "the fstab entry does not block boot" grep -q 'nofail' "$RELAY_FSTAB"

mkdir -p "$(dirname "$RELAY_DOCKER_CONFIG")"
write_daemon_json
check "a new daemon.json sets the data root" grep -q "\"data-root\": \"$RELAY_DATA_MOUNT/docker\"" "$RELAY_DOCKER_CONFIG"
printf '{"log-driver": "local", "data-root": "/var/lib/docker"}\n' >"$RELAY_DOCKER_CONFIG"
write_daemon_json
check "an existing daemon.json keeps its other keys" grep -q '"log-driver": "local"' "$RELAY_DOCKER_CONFIG"
check "an existing daemon.json gets the new data root" grep -q "\"data-root\": \"$RELAY_DATA_MOUNT/docker\"" "$RELAY_DOCKER_CONFIG"
check "a new daemon.json uses the systemd cgroup driver" grep -q 'native.cgroupdriver=systemd' "$RELAY_DOCKER_CONFIG"
printf '{"exec-opts": ["native.cgroupdriver=cgroupfs", "other=1"]}\n' >"$RELAY_DOCKER_CONFIG"
write_daemon_json
check "an existing cgroup driver is replaced" not grep -q 'cgroupfs' "$RELAY_DOCKER_CONFIG"
check "other exec-opts are kept" grep -q 'other=1' "$RELAY_DOCKER_CONFIG"
printf 'not json\n' >"$RELAY_DOCKER_CONFIG"
write_daemon_json >/dev/null 2>&1
check "an unreadable daemon.json is refused" test $? -ne 0
check "an unreadable daemon.json is left as it was" test "$(cat "$RELAY_DOCKER_CONFIG")" = "not json"

line_of() { grep -n -- "$1" "$CALLS" | head -1 | cut -d: -f1; }

: >"$CALLS"
RELAY_ENABLE_WORKER=yes enable_units
check "the first boot starts the metadata block" called "systemctl start relay-imds-block.service"
for timer in relay-beat relay-disk-check relay-failsafe; do
  check "the first boot starts $timer.timer" grep -Eq "^systemctl start .*$timer.timer" "$CALLS"
done
check "the first boot starts the worker without blocking" called "systemctl start --no-block relay-worker.service"
check "the block starts before the worker" test "$(line_of 'start relay-imds-block')" -lt "$(line_of 'start --no-block relay-worker')"
check "the worker is enabled before anything is started" test "$(line_of 'enable relay-worker.service')" -lt "$(line_of 'systemctl start ')"
check "the first boot does not start the one-shot services by hand" not grep -Eq "^systemctl start .*relay-(update-os|update-code|sync-host|fetch-secrets).service" "$CALLS"

: >"$CALLS"
fake systemctl <<'EOF2'
[[ $1 == start && $2 == relay-imds-block.service ]] && exit 1
exit 0
EOF2
( set -e; enable_units ) >/dev/null 2>&1
check "a block that fails to start stops the bootstrap" test $? -ne 0
check "a block that fails to start leaves the worker stopped" not called "start --no-block relay-worker"
check "a block that fails to start leaves the worker enabled" called "systemctl enable relay-worker.service"

finish
