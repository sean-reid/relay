#!/usr/bin/env bash
# relay-update-code runs a release's real relay-worker against a fake docker, which frees the build cache only on a release tree.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

REAL_PY=${RELAY_TEST_PYTHON:-$REPO_ROOT/.venv/bin/python}
if ! "$REAL_PY" -c 'import relay_worker' 2>/dev/null; then
  if [[ -n ${RELAY_REQUIRE_REAL_WORKER:-} ]]; then
    echo "FAIL no python with relay_worker at $REAL_PY"
    exit 1
  fi
  echo "skipped: no python with relay_worker at $REAL_PY"
  exit 0
fi
export REAL_PY

ORIGIN=$T/origin.git
SRC=$T/src
RELEASES=$RELAY_DATA/releases
export RELAY_REPO_URL=file://$ORIGIN
export UV_CACHE_DIR=$T/uvcache UV_PYTHON_INSTALL_DIR=$T/uvpython
origin_repo

for dir in "$REPO_ROOT"/packages/*/src; do
  mkdir -p "$SRC/${dir#"$REPO_ROOT"/}"
  cp -R "$dir/." "$SRC/${dir#"$REPO_ROOT"/}/"
done
cp -R "$REPO_ROOT/images/." "$SRC/images/"
find "$SRC" -name __pycache__ -prune -exec rm -rf {} +
printf 'lock\n' >"$SRC/uv.lock"

fake uv <<'EOF'
mkdir -p .venv/bin
cat >.venv/bin/relay-worker <<'STUB'
#!/bin/bash
here=$(cd "$(dirname "$0")/../.." && pwd)
PYTHONPATH=$(printf '%s:' "$here"/packages/*/src) exec "$REAL_PY" -c \
  'import sys; from relay_worker.main import main; sys.exit(main(sys.argv[1:]))' "$@"
STUB
chmod +x .venv/bin/relay-worker
EOF

fake docker <<'EOF'
mark() { printf '%s/docker-%s' "$T" "${1//[\/:]/_}"; }
case $1 in
  info)
    case $3 in
      *DockerRootDir*) echo "$T/data" ;;
      *) echo 25.0.0 ;;
    esac
    ;;
  image)
    if [[ $2 == inspect && -f $(mark "${@: -1}") ]]; then echo sha256:1; fi
    ;;
  build)
    if [[ -f $T/nospace ]]; then
      echo "ERROR: failed to solve: write /opt/lean: no space left on device" >&2
      exit 1
    fi
    while [[ $1 != --tag ]]; do shift; done
    : >"$(mark "$2")"
    ;;
esac
EOF

fake systemctl <<'EOF'
cat "$T/worker-state" 2>/dev/null || echo inactive
EOF

run() { "$WORKER_DIR/relay-update-code" >"$T/out" 2>&1; }
count() { grep -c -- "$1" "$CALLS" || true; }
target() { readlink "$RELAY_DATA/current"; }
sha() { git --git-dir="$ORIGIN" rev-parse "$1^{commit}"; }
line_of() { grep -n -m1 -- "$1" "$CALLS" | cut -d: -f1; }
PRUNE='docker builder prune --force --all'
BUILD='docker build --'
LOW=1000000

export RELAY_IMAGE_BUILD_GB=$LOW
release v1.0.0
param /relay/host/release v1.0.0
run
check "a first release succeeds" test $? -eq 0
check "a release tree prunes the build cache once" test "$(count "$PRUNE")" -eq 1
check "the prune comes before the first build" test "$(line_of "$PRUNE")" -lt "$(line_of "$BUILD")"
check "the images are built" test "$(count "$BUILD")" -ge 1
check "the free space is logged" grep -q 'free space on .*GB before pruning' "$T/out"
check "current points at the release" test "$(target)" = "$RELEASES/$(sha v1.0.0)"

: >"$CALLS"
printf 'x\n' >>"$SRC/uv.lock"
release v1.1.0
param /relay/host/release v1.1.0
run
check "a code only release succeeds" test $? -eq 0
check "a release that changes no image builds nothing" test "$(count "$BUILD")" -eq 0
check "a release that changes no image does not prune" test "$(count "$PRUNE")" -eq 0

: >"$CALLS"
printf '# two\n' >>"$SRC/images/lean/Dockerfile"
release v1.2.0
param /relay/host/release v1.2.0
export RELAY_IMAGE_BUILD_GB=0
run
check "enough free space succeeds" test $? -eq 0
check "enough free space builds the changed image" test "$(count "$BUILD")" -eq 1
check "enough free space does not prune" test "$(count "$PRUNE")" -eq 0

: >"$CALLS"
printf '# three\n' >>"$SRC/images/lean/Dockerfile"
release v1.3.0
param /relay/host/release v1.3.0
export RELAY_IMAGE_BUILD_GB=$LOW
echo active >"$T/worker-state"
run
check "a running worker still gets its build" test $? -eq 0
check "a running worker's cache is left alone" test "$(count "$PRUNE")" -eq 0
check "the build goes ahead beside a running worker" test "$(count "$BUILD")" -eq 1
rm "$T/worker-state"

: >"$CALLS"
rm -f "$T"/docker-*
(cd "$REPO_ROOT" && PYTHONPATH=$(printf '%s:' "$REPO_ROOT"/packages/*/src) "$REAL_PY" -c \
  'import sys; from relay_worker.main import main; sys.exit(main(sys.argv[1:]))' images build) >"$T/out" 2>&1
check "a checkout builds" test $? -eq 0
check "a checkout builds the missing images" test "$(count "$BUILD")" -ge 1
check "a checkout never prunes" test "$(count "$PRUNE")" -eq 0

: >"$CALLS"
printf '# four\n' >>"$SRC/images/lean/Dockerfile"
release v1.4.0
param /relay/host/release v1.4.0
touch "$T/nospace"
run
check "a build with no space left fails the update" test $? -ne 0
check "the failure says the disk is full" grep -q 'not enough disk space, .* GB free on .* and [0-9]* GB needed' "$T/out"
check "a failed build leaves current alone" test "$(target)" = "$RELEASES/$(sha v1.3.0)"

finish
