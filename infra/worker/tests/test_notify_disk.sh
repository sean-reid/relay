#!/usr/bin/env bash
# The failure notice and the disk check publish one fixed message to the owner topic and hold no credential.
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

mkdir -p "$RELAY_DATA/releases/abc123"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"
sends() { notices; }
published() { grep '^aws sns publish' "$CALLS" | tail -1; }

check "the environment file does not exist" test ! -e "$RELAY_RUN_DIR/env"
"$WORKER_DIR/relay-notify" relay-update-code.service
check "a failure notice is sent" test "$(sends)" -eq 1
check "the notice names the unit" grep -q 'relay-update-code.service' <<<"$(published)"
check "the notice names the release" grep -q 'release abc123' <<<"$(published)"
check "the notice goes to the topic in the parameter" grep -q -- "--topic-arn $TOPIC " <<<"$(published)"
check "the subject is the title" grep -q -- '--subject relay host update failed ' <<<"$(published)"
check "the message is marked a relay notice" grep -q '"relay.kind":{"DataType":"String","StringValue":"notice"}' <<<"$(published)"
check "the message is not urgent" grep -q '"relay.urgent":{"DataType":"String","StringValue":"false"}' <<<"$(published)"
check "the publish is bounded to five seconds" grep -q -- '--cli-connect-timeout 5 --cli-read-timeout 5' <<<"$(published)"
check "the topic is read from its parameter" called "ssm get-parameter --name $NOTICE_PARAMETER"

: >"$CALLS"
"$WORKER_DIR/relay-notify" relay-worker.service
check "a worker failure says the worker is not running" grep -q 'so the worker is not running on release abc123' <<<"$(published)"
check "a worker failure does not claim the worker starts" not grep -q 'starts on' <<<"$(published)"
: >"$CALLS"
"$WORKER_DIR/relay-notify" relay-fetch-secrets.service
check "a secrets failure names its unit" grep -q 'relay-fetch-secrets.service failed' <<<"$(published)"

: >"$CALLS"
touch "$SSM/.sns-broken"
"$WORKER_DIR/relay-notify" relay-update-os.service 2>"$T/err"
check "a failed publish still exits zero" test $? -eq 0
check "a failed publish is logged" grep -q "notice not sent" "$T/err"
rm "$SSM/.sns-broken"

: >"$CALLS"
rm "$SSM/_relay_config_notice_topic_arn"
"$WORKER_DIR/relay-notify" relay-update-os.service 2>"$T/err"
status=$?
check "a missing topic parameter publishes nothing" test "$(sends)" -eq 0
check "a missing topic parameter still exits zero" test $status -eq 0
check "a missing topic parameter is logged" grep -q "no notice topic" "$T/err"
param "$NOTICE_PARAMETER" "$TOPIC"

: >"$CALLS"
"$WORKER_DIR/relay-notify" 'bad;name'
status=$?
check "a bad unit name sends nothing" test "$(sends)" -eq 0
check "a bad unit name still exits zero" test $status -eq 0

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
check "prune runs while nothing is active" called "docker builder prune --force --keep-storage 25GB"

"$WORKER_DIR/relay-disk" bogus 2>/dev/null
check "an unknown subcommand fails" test $? -ne 0

finish
