#!/usr/bin/env bash
# relay-disk prune removes superseded sandbox images through the installed release, as the relay user, after the build cache; check names what they hold.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox
fake_flock
fake_runuser

param "$NOTICE_PARAMETER" "$TOPIC"

fake df <<'EOF'
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 100 %s 100 %s%% /data\n' "$(cat "$T/used")" "$(cat "$T/used")"
EOF
fake systemctl <<'EOF'
[[ $1 == is-active ]] || exit 0
state=$(cat "$T/unit-state")
echo "$state"
[[ $state == active ]]
EOF
fake docker <<'EOF'
[[ ! -f $T/cache-prune-fails ]]
EOF
fake timeout <<'EOF'
shift 3
exec "$@"
EOF

BIN=$RELAY_DATA/releases/abc123/.venv/bin
mkdir -p "$BIN"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"
cat >"$BIN/relay-worker" <<'EOF'
#!/bin/bash
echo "relay-worker $* as=${RUNAS:-root} bytecode=${PYTHONDONTWRITEBYTECODE:-0} tmp=${TMPDIR:-unset}" >>"$CALLS"
if [[ -f $T/no-images-commands ]]; then
  echo "usage: relay-worker images: invalid choice" >&2
  exit 2
fi
case $2 in
  prune)
    echo "removed relay-lean-sandbox:0123456789abcdef 13.5GB"
    [[ ! -f $T/prune-fails ]]
    ;;
  list)
    echo "relay-lean-sandbox 179ce64d1d64ce3c current 13.5GB"
    echo "relay-lean-sandbox 0123456789abcdef superseded 13.4GB"
    echo "relay-python 0000111122223333 superseded 866MB"
    echo "relay-other 1111222233334444 unknown 5GB"
    echo "build cache 69.5GB (14GB reclaimable)"
    ;;
esac
EOF
chmod +x "$BIN/relay-worker"
LOCK=$RELAY_DATA/releases/.images.lock

order() { grep -n -e "$1" "$CALLS" | head -1 | cut -d: -f1; }

echo inactive >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "prune runs the image prune through the installed release" called "relay-worker images prune"
check "the image prune runs after the cache prune" test "$(order 'docker builder prune')" -lt "$(order 'relay-worker images prune')"
check "what was removed and its size are logged" grep -q 'images: removed relay-lean-sandbox:0123456789abcdef 13.5GB' "$T/err"
check "the image prune runs as the relay user" called 'relay-worker images prune as=relay'
check "the image prune writes no bytecode" called 'images prune as=relay bytecode=1'
check "the image prune's temp files go on the data volume" called "images prune as=relay bytecode=1 tmp=$RELAY_DATA/tmp"
check "the image prune is wrapped in runuser for relay" called 'runuser -u relay -- env PYTHONDONTWRITEBYTECODE=1'
check "the image prune takes the images lock" called "flock -n -E 75 $LOCK"
check "the worker is never run as root" not called 'as=root'

: >"$CALLS"
echo active >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune 2>/dev/null
check "no image prune while the worker is active" not called "relay-worker images"
echo activating >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune 2>/dev/null
check "no image prune while an update is starting" not called "relay-worker images"

: >"$CALLS"
echo inactive >"$T/unit-state"
touch "$T/prune-fails"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "a failed image prune still exits zero" test $? -eq 0
check "a failed image prune is logged" grep -q 'the image prune exited 1' "$T/err"
rm "$T/prune-fails"

: >"$CALLS"
touch "$T/cache-prune-fails"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "a failed cache prune still exits zero" test $? -eq 0
check "a failed cache prune is logged" grep -q 'the cache prune exited 1' "$T/err"
check "a failed cache prune still runs the image prune" called "relay-worker images prune"
rm "$T/cache-prune-fails"

: >"$CALLS"
touch "$T/no-images-commands"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "a release without the prune command exits zero" test $? -eq 0
check "a release without the prune command is logged once" test "$(grep -c 'this release has no image prune' "$T/err")" -eq 1
check "a release without the prune command logs no usage text" not grep -q 'images:' "$T/err"
rm "$T/no-images-commands"

: >"$CALLS"
exec 7>"$LOCK"
flock -n 7
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "a held images lock still exits zero" test $? -eq 0
check "a held images lock skips the image prune" not called "images prune as="
check "a held images lock is logged" grep -q 'an update holds the images lock' "$T/err"
check "a held images lock leaves the cache prune running" called "docker builder prune"
exec 7>&-
"$WORKER_DIR/relay-disk" prune 2>/dev/null
check "a released images lock lets the prune run" called "relay-worker images prune"

: >"$CALLS"
mv "$BIN/relay-worker" "$BIN/relay-worker.away"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "no installed release skips the image prune and exits zero" test $? -eq 0
check "the skip is logged" grep -q 'no release installed' "$T/err"
check "the cache prune still ran" called "docker builder prune"
mv "$BIN/relay-worker.away" "$BIN/relay-worker"

: >"$CALLS"
echo 85 >"$T/used"
"$WORKER_DIR/relay-disk" check
check "the notice names the superseded images and their sizes" grep -q 'Superseded sandbox images hold relay-lean-sandbox:0123456789abcdef 13.4GB, relay-python:0000111122223333 866MB\.' "$CALLS"
check "the current image is not listed as held" not grep -q 'hold.*179ce64d1d64ce3c' "$CALLS"
check "an image with an unknown current tag is not listed as held" not grep -q 'hold.*relay-other' "$CALLS"
check "the listing runs as the relay user" called 'relay-worker images list as=relay bytecode=1'
check "the listing is bounded to ten seconds" called 'timeout -k 30 10 runuser -u relay'
check "the listing never runs as root" not called 'as=root'

: >"$CALLS"
rm -f "$RELAY_STATE_DIR/disk-notice.stamp"
touch "$T/no-images-commands"
"$WORKER_DIR/relay-disk" check
check "a release without a listing still sends the notice" test "$(notices)" -eq 1
check "a release without a listing names no images" not grep -q 'Superseded' "$CALLS"
rm "$T/no-images-commands"

: >"$CALLS"
rm -f "$RELAY_STATE_DIR/disk-notice.stamp"
rm "$BIN/relay-worker"
"$WORKER_DIR/relay-disk" check
check "without a release the notice still goes out" test "$(notices)" -eq 1
check "without a release the notice names no images" not grep -q 'Superseded' "$CALLS"

finish
