#!/bin/bash
# Installs relay on a new worker machine. user_data puts this file and its settings on the machine
# and starts relay-first-boot.service, which runs it at every boot until it has finished once.
# Every run arms a power-off first and cancels it only after the setup has succeeded.
set -uo pipefail

ENV_FILE=${RELAY_FIRST_BOOT_ENV:-/etc/relay-first-boot.env}
DONE=${RELAY_FIRST_BOOT_DONE:-/var/lib/relay/first-boot-done}
SRC=${RELAY_FIRST_BOOT_SRC:-/var/lib/relay/src}
URL=${RELAY_REPO_URL:-https://github.com/sean-reid/relay.git}
MINUTES=${RELAY_FIRST_BOOT_MINUTES:-45}

log() { printf 'relay-first-boot: %s\n' "$*" >&2; }

fail() {
  log "$* The machine powers itself off $MINUTES minutes after this attempt began."
  exit 1
}

setup() {
  local head
  [[ -r $ENV_FILE ]] || fail "No $ENV_FILE."
  # shellcheck source=/dev/null
  . "$ENV_FILE"
  [[ ${RELAY_RELEASE:-} =~ ^[0-9a-f]{40}$ ]] || fail "The release in $ENV_FILE is not a commit."
  [[ ${RELAY_DATA_VOLUME_ID:-} =~ ^vol-[0-9a-f]+$ ]] || fail "The data volume id is not one."
  dnf install -y --setopt=install_weak_deps=False git || fail "dnf could not install git."
  rm -rf "$SRC"
  install -d -m 0755 "$(dirname "$DONE")" "$SRC" || fail "Could not make $SRC."
  git -C "$SRC" init --quiet || fail "git init failed."
  git -C "$SRC" fetch --quiet --depth 1 "$URL" "$RELAY_RELEASE" || fail "Could not fetch $RELAY_RELEASE."
  git -C "$SRC" checkout --quiet FETCH_HEAD || fail "Could not check out $RELAY_RELEASE."
  head=$(git -C "$SRC" rev-parse HEAD) || fail "Could not read the commit."
  [[ $head == "$RELAY_RELEASE" ]] || fail "The checkout is at $head, not $RELAY_RELEASE."
  RELAY_DATA_VOLUME_ID=$RELAY_DATA_VOLUME_ID "$SRC/infra/worker/bootstrap.sh" || fail "bootstrap.sh failed."
}

main() {
  if [[ -e $DONE ]]; then
    log "already done"
    return 0
  fi
  shutdown -P "+$MINUTES" || log "could not arm the power-off"
  setup
  shutdown -c || fail "Could not cancel the power-off."
  if ! touch "$DONE"; then
    shutdown -P "+$MINUTES"
    fail "Could not mark the setup done."
  fi
  log "done"
}

[[ ${BASH_SOURCE[0]} != "$0" ]] || main "$@"
