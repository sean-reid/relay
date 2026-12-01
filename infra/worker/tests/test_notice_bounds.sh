#!/usr/bin/env bash
# A notice needs no region in the environment, ends at its time bound, and never holds up the power-off.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

command -v timeout >/dev/null 2>&1 || {
  echo "timeout is not installed, skipped"
  exit 0
}

param "$NOTICE_PARAMETER" "$TOPIC"
unset AWS_REGION AWS_DEFAULT_REGION

fake curl <<'EOF'
case "$*" in
  *"-X PUT"*) echo token-abc ;;
  *placement/region) cat >/dev/null; echo eu-west-2 ;;
  *) exit 22 ;;
esac
EOF
fake systemctl <<'EOF'
[[ $1 == is-active ]] && exit 3
exit 0
EOF
fake pgrep <<<'exit 1'
mkdir -p "$RELAY_DATA/releases/abc123"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"

"$WORKER_DIR/relay-notify" relay-update-code.service 2>"$T/err"
check "a notice goes out with no region in the environment" test "$(notices)" -eq 1
check "the publish names the region of the topic" called "sns publish --region eu-west-2 --topic-arn $TOPIC"
check "nothing was logged" test ! -s "$T/err"

: >"$CALLS"
export RELAY_NOTICE_SECONDS=2
touch "$SSM/.sns-slow"
started=$(date +%s)
"$WORKER_DIR/relay-notify" relay-update-code.service 2>"$T/err"
status=$?
elapsed=$(($(date +%s) - started))
check "a stalled publish still exits zero" test $status -eq 0
check "a stalled publish ends at its bound" test "$elapsed" -lt 10
check "a stalled publish is logged" grep -q "notice not sent" "$T/err"

SINCE=$RELAY_STATE_DIR/worker-down-since
echo $(($(date +%s) - 7200)) >"$SINCE"
: >"$CALLS"
started=$(date +%s)
"$WORKER_DIR/relay-failsafe" 2>"$T/err"
elapsed=$(($(date +%s) - started))
check "the failsafe powers off while the notice stalls" called "systemctl poweroff --no-block"
check "the failsafe does not wait out the stall" test "$elapsed" -lt 10

echo $(($(date +%s) - 7200)) >"$SINCE"
: >"$CALLS"
export RELAY_NOTICE_SECONDS=4
"$WORKER_DIR/relay-failsafe" 2>"$T/err" &
pid=$!
sleep 1
kill -TERM "$pid" 2>/dev/null
wait "$pid" 2>/dev/null
check "the failsafe powers off when it is told to stop during the notice" called "systemctl poweroff --no-block"

finish
