#!/usr/bin/env bash
# First-boot setup for the worker host (Amazon Linux 2023); safe to run again as root.
set -euo pipefail

UV_VERSION=0.13.7
UV_SHA256_AARCH64=71279f8d3c67241e807b9d8db872d1bf541579fb9f08b7d1eb1682196d1e57dc
UV_SHA256_X86_64=c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83
REPO_URL=${RELAY_REPO_URL:-https://github.com/sean-reid/relay.git}
PACKAGES=(docker git chrony dnf-plugins-core)
DATA_DEVICE=${RELAY_DATA_DEVICE:-/dev/sdf}
DATA_LABEL='relay-data'
DATA_MOUNT=${RELAY_DATA_MOUNT:-/data}
DEVICE_WAIT=${RELAY_DEVICE_WAIT:-60}
FSTAB=${RELAY_FSTAB:-/etc/fstab}
SERVICE_USER=relay
SCRIPTS=(relay-after-stop relay-fetch-secrets relay-update-os relay-update-code relay-notify relay-disk)
ENABLED=(docker.service chronyd.service amazon-ssm-agent.service relay-fetch-secrets.service
  relay-update-os.service relay-update-code.service relay-beat.timer relay-disk-check.timer
  relay-disk-prune.timer)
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

# Formats the data volume only when it holds no filesystem at all; one that is already
# ours is left alone, and any other is refused.
prepare_volume() {
  local waited=0 type label
  while [[ ! -e $DATA_DEVICE ]]; do
    ((waited < DEVICE_WAIT)) || die "the data volume $DATA_DEVICE did not appear"
    sleep 1
    waited=$((waited + 1))
  done
  type=$(blkid -p -o value -s TYPE "$DATA_DEVICE" 2>/dev/null || true)
  label=$(blkid -p -o value -s LABEL "$DATA_DEVICE" 2>/dev/null || true)
  if [[ -z $type ]]; then
    log "formatting $DATA_DEVICE"
    mkfs.ext4 -q -L "$DATA_LABEL" "$DATA_DEVICE"
  elif [[ $label != "$DATA_LABEL" ]]; then
    die "refusing to touch $DATA_DEVICE: it holds a $type filesystem labelled '${label}'"
  fi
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
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$relay/work"
  install -d -m 0710 -o root -g root "$DATA_MOUNT/docker"
  install -d -m 0755 /var/lib/relay /usr/local/lib/relay
}

configure_docker() {
  install -d -m 0755 /etc/docker
  printf '{\n  "data-root": "%s/docker"\n}\n' "$DATA_MOUNT" >/etc/docker/daemon.json
  install -d -m 0755 /etc/systemd/system/docker.service.d
  install -m 0644 "$SRC/docker-relay.conf" /etc/systemd/system/docker.service.d/relay.conf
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
  local file
  for file in "${SCRIPTS[@]}"; do
    install -m 0755 "$SRC/$file" "/usr/local/sbin/$file"
  done
  install -m 0755 "$SRC/bootstrap.sh" /usr/local/sbin/relay-bootstrap
  install -m 0644 "$SRC/relay-host-lib.sh" /usr/local/lib/relay/relay-host-lib.sh
  for file in "$SRC"/relay-*.service "$SRC"/relay-*.timer; do
    install -m 0644 "$file" /etc/systemd/system/
  done
}

enable_units() {
  systemctl daemon-reload
  systemctl enable "${ENABLED[@]}"
  if [[ ${RELAY_ENABLE_WORKER:-yes} == yes ]]; then
    systemctl enable relay-worker.service
    systemctl start --no-block relay-worker.service
  fi
}

main() {
  [[ $EUID -eq 0 ]] || die "run as root"
  install_packages
  install_uv
  prepare_volume
  mount_volume
  create_user
  make_directories
  find_source "$@"
  configure_docker
  install_files
  enable_units
  log "done"
}

[[ ${BASH_SOURCE[0]} != "$0" ]] || main "$@"
