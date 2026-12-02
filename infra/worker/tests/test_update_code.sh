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

git init --quiet --bare "$ORIGIN"
git --git-dir="$ORIGIN" config uploadpack.allowAnySHA1InWant true
mkdir -p "$SRC/images/lean"
N=0

# Commits $SRC's files to the origin's main and tags the commit. Built with fast-import so the
# fixture needs no identity configuration.
release() {
  local file n=$((N += 1))
  {
    printf 'commit refs/heads/main\nmark :%s\ncommitter t <t@example.invalid> %s +0000\ndata 4\nrel\n' "$n" "$((1700000000 + n))"
    ((n == 1)) || printf 'from refs/heads/main^0\n'
    printf 'deleteall\n'
    while IFS= read -r file; do
      printf 'M 100644 inline %s\ndata %s\n' "$file" "$(wc -c <"$SRC/$file" | tr -d ' ')"
      cat "$SRC/$file"
      printf '\n'
    done < <(cd "$SRC" && find . -type f | sed 's|^\./||' | sort)
    printf 'reset refs/tags/%s\nfrom :%s\n\n' "$1" "$n"
  } | git --git-dir="$ORIGIN" fast-import --quiet
}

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
    echo "images-build cwd=$(pwd) current=$(readlink "$RELAY_DATA/current")" >>"$CALLS"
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
check "a first release builds the images" test "$(count images-build)" -eq 1
check "images build in the new tree" called "images-build cwd=$RELEASES/$(sha v1.0.0)"

: >"$CALLS"
run
check "the same parameter succeeds" test $? -eq 0
check "the same parameter does not sync" test "$(count uv)" -eq 0
check "the same parameter does not build" test "$(count images-build)" -eq 0
check "the same parameter keeps current" test "$(target)" = "$RELEASES/$(sha v1.0.0)"

printf 'v2\n' >"$SRC/code.txt"
release v1.1.0
param /relay/host/release v1.1.0
: >"$CALLS"
run
check "a code only release switches current" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
check "a code only release syncs once" test "$(count 'uv sync')" -eq 1
check "a code only release does not build images" test "$(count images-build)" -eq 0
check "the old tree is kept" test -f "$RELEASES/$(sha v1.0.0)/.ready"

printf 'FROM scratch\nRUN true\n' >"$SRC/images/lean/Dockerfile"
release v1.2.0
param /relay/host/release v1.2.0
: >"$CALLS"
run
check "an images release switches current" test "$(target)" = "$RELEASES/$(sha v1.2.0)"
check "an images release builds once" test "$(count images-build)" -eq 1
check "images build before the switch" called "images-build cwd=$RELEASES/$(sha v1.2.0) current=$RELEASES/$(sha v1.1.0)"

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
check "a failed smoke check builds no images" test "$(count images-build)" -eq 0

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
check "a failed image build fails the unit" test $? -ne 0
check "a failed image build leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.4.0)"

param /relay/host/release "$(sha v1.1.0)"
run
check "a full commit id works, and rolls back" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
check "a rollback is remembered" test "$(cat "$RELEASES/.requested")" = "$(sha v1.1.0)"

trees=$(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')
check "no more than three trees are kept" test "$trees" -le 3
check "the live tree is among them" test -f "$(target)/.ready"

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
check "an unreadable parameter keeps current" test "$(target)" = "$RELEASES/$(sha v1.1.0)"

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
check "an update waits while a prune holds the images lock" test "$(count images-build)" -eq 0
check "a waiting update leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.1.0)"
touch "$T/release"
wait "$holder"
wait "$updater"
check "the update proceeds when the lock is released" test "$(target)" = "$RELEASES/$(sha v1.6.0)"
check "the update built the images" test "$(count images-build)" -eq 1

finish
