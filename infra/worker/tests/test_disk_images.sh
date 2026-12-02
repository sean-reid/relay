#!/usr/bin/env bash
# relay-disk prune removes superseded sandbox images through the installed release, after the build cache; check names what they hold.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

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
fake docker <<<'exit 0'

BIN=$RELAY_DATA/releases/abc123/.venv/bin
mkdir -p "$BIN"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"
cat >"$BIN/relay-worker" <<'EOF'
#!/bin/bash
echo "relay-worker $*" >>"$CALLS"
case $2 in
  prune)
    echo "removed relay-lean-sandbox:0123456789abcdef 13.5GB"
    [[ ! -f $T/prune-fails ]]
    ;;
  list)
    echo "relay-lean-sandbox 179ce64d1d64ce3c current 13.5GB"
    echo "relay-lean-sandbox 0123456789abcdef superseded 13.4GB"
    echo "relay-python 0000111122223333 superseded 866MB"
    echo "build cache 69.5GB (14GB reclaimable)"
    ;;
esac
EOF
chmod +x "$BIN/relay-worker"

order() { grep -n -e "$1" "$CALLS" | head -1 | cut -d: -f1; }

echo inactive >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune 2>"$T/err"
check "prune runs the image prune through the installed release" called "relay-worker images prune"
check "the image prune runs after the cache prune" test "$(order 'docker builder prune')" -lt "$(order 'relay-worker images prune')"
check "what was removed and its size are logged" grep -q 'images: removed relay-lean-sandbox:0123456789abcdef 13.5GB' "$T/err"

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

: >"$CALLS"
rm -f "$RELAY_STATE_DIR/disk-notice.stamp"
rm "$BIN/relay-worker"
"$WORKER_DIR/relay-disk" check
check "without a release the notice still goes out" test "$(notices)" -eq 1
check "without a release the notice names no images" not grep -q 'Superseded' "$CALLS"

finish
