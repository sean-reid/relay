#!/usr/bin/env bash
# The failure notice and the disk check send one fixed message and keep credentials off argument lists.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export PUSHOVER_API_TOKEN=tokenSECRET1111 PUSHOVER_USER_KEY=userSECRET2222
export RELAY_PUSHOVER_URL=https://pushover.invalid/1/messages.json

fake curl <<'EOF'
cat >>"$T/curl-stdin"
[[ -f $T/curl-fails ]] && exit 7
exit 0
EOF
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

mkdir -p "$RELAY_DATA/releases/abc123"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"
sends() { grep -c 'curl' "$CALLS" || true; }

"$WORKER_DIR/relay-notify" relay-update-code.service
check "a failure notice is sent" test "$(sends)" -eq 1
check "the notice names the unit" grep -q 'relay-update-code.service' "$T/curl-stdin"
check "the notice names the release" grep -q 'release abc123' "$T/curl-stdin"
check "the notice reaches the Pushover address" called "https://pushover.invalid/1/messages.json"
check "the notice is bounded to five seconds" called "--max-time 5"
for secret in "$PUSHOVER_API_TOKEN" "$PUSHOVER_USER_KEY"; do
  check "no argument holds $secret" not grep -q "$secret" "$CALLS"
  check "the credentials travel on stdin" grep -q "$secret" "$T/curl-stdin"
done

: >"$T/curl-stdin"
"$WORKER_DIR/relay-notify" relay-worker.service
check "a worker failure says the worker is not running" grep -q 'so the worker is not running on release abc123' "$T/curl-stdin"
check "a worker failure does not claim the worker starts" not grep -q 'starts on' "$T/curl-stdin"
: >"$T/curl-stdin"
"$WORKER_DIR/relay-notify" relay-fetch-secrets.service
check "a secrets failure names its unit" grep -q 'relay-fetch-secrets.service failed' "$T/curl-stdin"

: >"$CALLS"
touch "$T/curl-fails"
"$WORKER_DIR/relay-notify" relay-update-os.service
check "a failed send still exits zero" test $? -eq 0
rm "$T/curl-fails"

: >"$CALLS"
"$WORKER_DIR/relay-notify" 'bad;name'
status=$?
check "a bad unit name sends nothing" test "$(sends)" -eq 0
check "a bad unit name still exits zero" test $status -eq 0

: >"$CALLS"
PUSHOVER_API_TOKEN='' "$WORKER_DIR/relay-notify" relay-update-os.service
status=$?
check "no credentials sends nothing" test "$(sends)" -eq 0
check "no credentials still exits zero" test $status -eq 0

: >"$CALLS"
echo 70 >"$T/used"
"$WORKER_DIR/relay-disk" check
check "a disk at 70 percent sends nothing" test "$(sends)" -eq 0

echo 81 >"$T/used"
"$WORKER_DIR/relay-disk" check
check "a disk at 81 percent sends one notice" test "$(sends)" -eq 1
"$WORKER_DIR/relay-disk" check
check "the next check inside a day stays quiet" test "$(sends)" -eq 1
echo 100 >"$RELAY_STATE_DIR/disk-notice.stamp"
"$WORKER_DIR/relay-disk" check
check "a check a day later sends again" test "$(sends)" -eq 2

: >"$CALLS"
echo active >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune
check "no prune while the worker is active" not called "docker"
echo activating >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune
check "no prune while the worker is starting" not called "docker"
echo inactive >"$T/unit-state"
"$WORKER_DIR/relay-disk" prune
check "prune runs while nothing is active" called "docker builder prune --force --filter until=168h"

"$WORKER_DIR/relay-disk" bogus 2>/dev/null
check "an unknown subcommand fails" test $? -ne 0

finish
