#!/usr/bin/env bash
# First-boot setup for the worker host (Amazon Linux 2023); safe to run again as root.
set -euo pipefail

UV_VERSION=0.13.7
UV_SHA256_AARCH64=71279f8d3c67241e807b9d8db872d1bf541579fb9f08b7d1eb1682196d1e57dc
UV_SHA256_X86_64=c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83
REPO_URL=${RELAY_REPO_URL:-https://github.com/sean-reid/relay.git}
PACKAGES=(docker git chrony dnf-plugins-core)
BY_ID_DIR=${RELAY_BY_ID_DIR:-/dev/disk/by-id}
DATA_DEVICE=
DOCKER_CONFIG=${RELAY_DOCKER_CONFIG:-/etc/docker/daemon.json}
DATA_LABEL='relay-data'
DATA_MOUNT=${RELAY_DATA_MOUNT:-/data}
DEVICE_WAIT=${RELAY_DEVICE_WAIT:-60}
FSTAB=${RELAY_FSTAB:-/etc/fstab}
SERVICE_USER=relay
TIMERS=(relay-beat.timer relay-disk-check.timer relay-failsafe.timer)
ENABLED=(docker.service relay-imds-block.service chronyd.service amazon-ssm-agent.service relay-fetch-secrets.service
  relay-update-os.service relay-update-code.service relay-sync-host.service "${TIMERS[@]}")
SRC=
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

log() { printf 'bootstrap: %s\n' "$*" >&2; }

die() {
  log "$*"
  exit 1
}

install_packages() {
  dnf install -y --setopt=install_weak_deps=False "${PACKAGES[@]}"
}

install_uv() {
  local arch sum dir
  if command -v uv >/dev/null 2>&1 && [[ $(uv --version) == "uv $UV_VERSION"* ]]; then
    return 0
  fi
  case $(uname -m) in
    aarch64) arch=aarch64 sum=$UV_SHA256_AARCH64 ;;
    x86_64) arch=x86_64 sum=$UV_SHA256_X86_64 ;;
    *) die "no pinned uv build for $(uname -m)" ;;
  esac
  dir=$(mktemp -d)
  curl -fsSL --retry 3 -o "$dir/uv.tar.gz" \
    "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$arch-unknown-linux-gnu.tar.gz"
  printf '%s  %s\n' "$sum" "$dir/uv.tar.gz" | sha256sum -c - >/dev/null || die "the uv download failed its checksum"
  tar -xzf "$dir/uv.tar.gz" -C "$dir"
  install -m 0755 "$dir/uv-$arch-unknown-linux-gnu/uv" /usr/local/bin/uv
  rm -rf "$dir"
}

# The data volume's device, from its EBS volume id (RELAY_DATA_VOLUME_ID, for example vol-0abc123).
find_device() {
  local id=${RELAY_DATA_VOLUME_ID:-} waited=0
  [[ $id =~ ^vol-[0-9a-f]+$ ]] || die "set RELAY_DATA_VOLUME_ID to the data volume's id (vol-...)"
  DATA_DEVICE=$BY_ID_DIR/nvme-Amazon_Elastic_Block_Store_${id/-/}
  while [[ ! -e $DATA_DEVICE ]]; do
    ((waited < DEVICE_WAIT)) || die "the data volume $id did not appear at $DATA_DEVICE"
    sleep 1
    waited=$((waited + 1))
  done
}

# Formats the data volume only when every probe finds nothing on it. A filesystem that is
# already ours is adopted; a partition table, a child partition, a signature, a mount, the
# root disk, or a probe that fails is a refusal.
prepare_volume() {
  local real type label rc=0 names mounts signatures
  real=$(readlink -f "$DATA_DEVICE")
  names=$(lsblk -nr -o NAME "$real") || die "cannot list $real"
  mounts=$(lsblk -nr -o MOUNTPOINT "$real") || die "cannot list the mounts of $real"
  if grep -qx / <<<"$mounts"; then
    die "refusing to touch $DATA_DEVICE: it holds the root filesystem"
  fi
  type=$(blkid -p -o value -s TYPE "$real" 2>/dev/null) || rc=$?
  label=$(blkid -p -o value -s LABEL "$real" 2>/dev/null || true)
  ((rc == 0 || rc == 2)) || die "refusing to touch $DATA_DEVICE: blkid failed with status $rc"
  if [[ $(wc -l <<<"$names") -eq 1 && $type == ext4 && $label == "$DATA_LABEL" ]]; then
    return 0
  fi
  if [[ -n $type ]]; then
    die "refusing to touch $DATA_DEVICE: it holds a $type filesystem labelled '$label'"
  fi
  if grep -q . <<<"$mounts"; then
    die "refusing to touch $DATA_DEVICE: it or a partition on it is mounted"
  fi
  if [[ $(wc -l <<<"$names") -ne 1 ]]; then
    die "refusing to touch $DATA_DEVICE: it has partitions"
  fi
  signatures=$(wipefs -n "$real") || die "refusing to touch $DATA_DEVICE: wipefs failed"
  if [[ -n $signatures ]]; then
    die "refusing to touch $DATA_DEVICE: it already holds a signature or partition table"
  fi
  log "formatting $DATA_DEVICE"
  mkfs.ext4 -q -L "$DATA_LABEL" "$real"
}

mount_volume() {
  local line="LABEL=$DATA_LABEL $DATA_MOUNT ext4 defaults,nofail,x-systemd.device-timeout=60 0 2"
  grep -qxF "$line" "$FSTAB" 2>/dev/null || echo "$line" >>"$FSTAB"
  mkdir -p "$DATA_MOUNT"
  systemctl daemon-reload
  mountpoint -q "$DATA_MOUNT" || mount "$DATA_MOUNT"
}

create_user() {
  id -u "$SERVICE_USER" >/dev/null 2>&1 ||
    useradd --system --no-create-home --home-dir "$DATA_MOUNT/relay/home" \
      --shell /usr/sbin/nologin --groups docker "$SERVICE_USER"
}

make_directories() {
  local relay=$DATA_MOUNT/relay
  install -d -m 0755 -o "$SERVICE_USER" -g "$SERVICE_USER" "$relay" "$relay/releases" "$relay/cache" "$relay/python"
  install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$relay/home"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$relay/work" "$relay/tmp"
  install -d -m 0710 -o root -g root "$DATA_MOUNT/docker"
  install -d -m 0755 /var/lib/relay /usr/local/lib/relay
}

# Sets data-root and the systemd cgroup driver in daemon.json, keeping any other keys already there.
write_daemon_json() {
  install -d -m 0755 "$(dirname "$DOCKER_CONFIG")"
  python3 -I -c '
import json, os, sys
path, root = sys.argv[1], sys.argv[2]
config = {}
if os.path.exists(path):
    with open(path) as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        sys.exit("daemon.json is not an object")
config["data-root"] = root
options = [o for o in config.get("exec-opts", []) if not o.startswith("native.cgroupdriver=")]
config["exec-opts"] = options + ["native.cgroupdriver=systemd"]
with open(path + ".new", "w") as handle:
    json.dump(config, handle, indent=2)
    handle.write("\n")
os.replace(path + ".new", path)
' "$DOCKER_CONFIG" "$DATA_MOUNT/docker"
}

# Uses this checkout when the script sits beside the unit files, else clones the repository.
find_source() {
  if [[ -f $HERE/relay-worker.service ]]; then
    SRC=$HERE
    return 0
  fi
  local ref=${1:-main} dir=/var/lib/relay/src
  rm -rf "$dir"
  git clone --quiet --depth 1 --branch "$ref" "$REPO_URL" "$dir"
  SRC=$dir/infra/worker
}

install_files() {
  "$SRC/relay-sync-host" "$SRC"
}

enable_units() {
  systemctl daemon-reload
  systemctl enable "${ENABLED[@]}"
  if [[ ${RELAY_ENABLE_WORKER:-yes} == yes ]]; then
    systemctl enable relay-worker.service
  fi
  systemctl start "${TIMERS[@]}"
  systemctl start relay-imds-block.service
  if [[ ${RELAY_ENABLE_WORKER:-yes} == yes ]]; then
    systemctl start --no-block relay-worker.service
  fi
}

main() {
  [[ $EUID -eq 0 ]] || die "run as root"
  install_packages
  install_uv
  find_device
  prepare_volume
  mount_volume
  create_user
  make_directories
  find_source "$@"
  write_daemon_json
  install_files
  enable_units
  log "done"
}

[[ ${BASH_SOURCE[0]} != "$0" ]] || main "$@"
