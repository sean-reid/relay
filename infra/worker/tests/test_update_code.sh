#!/usr/bin/env bash
# The code update does nothing when nothing changed, and switches only after the new tree passes.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

ORIGIN=$T/origin.git
SRC=$T/src
RELEASES=$RELAY_DATA/releases
export RELAY_REPO_URL=file://$ORIGIN
export UV_CACHE_DIR=$T/uvcache UV_PYTHON_INSTALL_DIR=$T/uvpython

origin_repo

fake uv <<'EOF'
mkdir -p .venv/bin
cat >.venv/bin/relay-worker <<'STUB'
#!/bin/bash
here=$(cd "$(dirname "$0")/../.." && pwd)
case $1 in
  loop)
    [[ ! -f $here/BROKEN ]] || exit 1
    line="usage: relay-worker loop"
    [[ -f $here/NO_IDLE ]] || line="$line [--exit-when-idle SECONDS]"
    [[ -f $here/NO_UPTIME ]] || line="$line [--min-uptime SECONDS]"
    echo "$line"
    ;;
  images)
    [[ $2 != prune ]] || exit 2
    if [[ $3 == --help ]]; then
      [[ ! -f $here/NO_IMAGES_CMD ]]
      exit
    fi
    if [[ -f $T/unpublished ]]; then
      echo "images-pull unpublished ${*:3}" >>"$CALLS"
      exit 3
    fi
    echo "images-pull cwd=$(pwd) current=$(readlink "$RELAY_DATA/current")" >>"$CALLS"
    [[ ! -f $here/IMAGES_FAIL ]]
    ;;
  lifecycle)
    [[ ! -f $here/NO_LIFECYCLE ]]
    ;;
esac
STUB
chmod +x .venv/bin/relay-worker
EOF

run() { "$WORKER_DIR/relay-update-code" >"$T/out" 2>&1; }
count() { grep -c -- "$1" "$CALLS" || true; }
target() { readlink "$RELAY_DATA/current"; }
sha() { git --git-dir="$ORIGIN" rev-parse "$1^{commit}"; }

printf 'v1\n' >"$SRC/code.txt"
printf 'lock\n' >"$SRC/uv.lock"
printf 'FROM scratch\n' >"$SRC/images/lean/Dockerfile"
release v1.0.0

run
check "no parameter fails" test $? -ne 0
check "no parameter leaves no current" test ! -e "$RELAY_DATA/current"

param /relay/host/release v1.0.0
run
check "a first release succeeds" test $? -eq 0
check "current points at the release tree" test "$(target)" = "$RELEASES/$(sha v1.0.0)"
check "the tree holds the checked out files" test "$(cat "$RELAY_DATA/current/code.txt")" = v1
check "the tree has its own venv" test -x "$RELAY_DATA/current/.venv/bin/relay-worker"
check "uv ran with the lockfile frozen" called "uv sync --frozen"
check "a first release pulls the images" test "$(count images-pull)" -eq 1
check "images pull in the new tree" called "images-pull cwd=$RELEASES/$(sha v1.0.0)"

: >"$CALLS"
run
check "the same parameter succeeds" test $? -eq 0
check "the same parameter does not sync" test "$(count uv)" -eq 0
check "the same parameter does not pull" test "$(count images-pull)" -eq 0
check "the same parameter keeps current" test "$(target)" = "$RELEASES/$(sha v1.0.0)"

printf 'v2\n' >"$SRC/code.txt"
release v1.1.0
param /relay/host/release v1.1.0
: >"$CALLS"
run
check "a code only release switches current" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
check "a code only release syncs once" test "$(count 'uv sync')" -eq 1
check "a code only release does not pull images" test "$(count images-pull)" -eq 0
check "the old tree is kept" test -f "$RELEASES/$(sha v1.0.0)/.ready"

printf 'FROM scratch\nRUN true\n' >"$SRC/images/lean/Dockerfile"
release v1.2.0
param /relay/host/release v1.2.0
: >"$CALLS"
run
check "an images release switches current" test "$(target)" = "$RELEASES/$(sha v1.2.0)"
check "an images release pulls once" test "$(count images-pull)" -eq 1
check "images pull before the switch" called "images-pull cwd=$RELEASES/$(sha v1.2.0) current=$RELEASES/$(sha v1.1.0)"

touch "$SRC/BROKEN"
printf 'v4\n' >"$SRC/code.txt"
release v1.3.0
rm "$SRC/BROKEN"
param /relay/host/release v1.3.0
: >"$CALLS"
run
check "a failed smoke check fails the unit" test $? -ne 0
check "a failed smoke check leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.2.0)"
check "a failed smoke check removes the tree" test ! -e "$RELEASES/$(sha v1.3.0)"
check "a failed smoke check pulls no images" test "$(count images-pull)" -eq 0

for missing in NO_IDLE NO_UPTIME NO_IMAGES_CMD NO_LIFECYCLE; do
  touch "$SRC/$missing"
  printf 'x\n' >>"$SRC/code.txt"
  release "no-$missing"
  rm "$SRC/$missing"
  param /relay/host/release "no-$missing"
  run
  check "a release without $missing is refused" test $? -ne 0
  check "a release without $missing leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.2.0)"
  check "a release without $missing leaves no tree" test ! -e "$RELEASES/$(sha "no-$missing")"
done

printf 'v5\n' >"$SRC/code.txt"
release v1.4.0
param /relay/host/release v1.4.0
run
check "a code only release after a failure switches" test "$(target)" = "$RELEASES/$(sha v1.4.0)"

touch "$SRC/IMAGES_FAIL"
printf 'FROM scratch\nRUN echo six\n' >"$SRC/images/lean/Dockerfile"
release v1.5.0
rm "$SRC/IMAGES_FAIL"
param /relay/host/release v1.5.0
run
check "a failed image pull fails the unit" test $? -ne 0
check "a failed image pull leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.4.0)"

param /relay/host/release "$(sha v1.1.0)"
run
check "a full commit id works, and rolls back" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
check "a rollback is remembered" test "$(cat "$RELEASES/.requested")" = "$(sha v1.1.0)"

trees=$(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')
check "no more than three trees are kept" test "$trees" -le 3
check "the live tree is among them" test -f "$(target)/.ready"

printf 'FROM scratch\nRUN echo six-b\n' >"$SRC/images/lean/Dockerfile"
release v1.5.1
param /relay/host/release v1.5.1
touch "$T/unpublished"
: >"$CALLS"
RELAY_IMAGES_WAIT_SECONDS=2 RELAY_IMAGES_POLL_SECONDS=1 run
check "images that are never published fail the unit" test $? -ne 0
check "images that are never published leave current alone" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
check "the failure says the images were not published" grep -q 'not published within 2 s' "$T/out"
check "the pull is tried again while waiting" test "$(count 'images-pull unpublished')" -ge 2
check "the first try may free disk space" test "$(count 'images-pull unpublished $')" -eq 1
check "the tries that follow do not free disk space again" test "$(count 'images-pull unpublished --no-room')" -ge 1

: >"$CALLS"
(sleep 2 && rm "$T/unpublished") &
RELAY_IMAGES_WAIT_SECONDS=30 RELAY_IMAGES_POLL_SECONDS=1 run
check "images published while waiting let the update finish" test $? -eq 0
check "the update switches once the images are there" test "$(target)" = "$RELEASES/$(sha v1.5.1)"

param /relay/host/release '-upload-pack=evil'
run
check "a release name that starts with a dash fails" test $? -ne 0
# shellcheck disable=SC2016
check "the fetch separates options from the release" grep -q -- '-- "$REPO_URL" "$1"' "$WORKER_DIR/relay-update-code"

param /relay/host/release 'v1;rm -rf'
run
check "a release name with shell characters fails" test $? -ne 0

touch "$SSM/.broken"
run
check "an unreadable parameter fails" test $? -ne 0
check "an unreadable parameter keeps current" test "$(target)" = "$RELEASES/$(sha v1.5.1)"

rm "$SSM/.broken"
fake_flock
printf 'FROM scratch\nRUN echo seven\n' >"$SRC/images/lean/Dockerfile"
release v1.6.0
param /relay/host/release v1.6.0
: >"$CALLS"
# shellcheck disable=SC2016
flock "$RELEASES/.images.lock" bash -c 'touch "$T/held"; while [[ ! -f $T/release ]]; do sleep 0.1; done' &
holder=$!
until [[ -f $T/held ]]; do sleep 0.1; done
run &
updater=$!
sleep 2
check "an update waits while a prune holds the images lock" test "$(count images-pull)" -eq 0
check "a waiting update leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.5.1)"
touch "$T/release"
wait "$holder"
wait "$updater"
check "the update proceeds when the lock is released" test "$(target)" = "$RELEASES/$(sha v1.6.0)"
check "the update pulled the images" test "$(count images-pull)" -eq 1

finish
