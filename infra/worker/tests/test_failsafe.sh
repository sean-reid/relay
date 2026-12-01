#!/usr/bin/env bash
# The failsafe powers the box off, with a notice, after 30 minutes of a down worker and nothing holding it.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export PUSHOVER_API_TOKEN=tokenAAA PUSHOVER_USER_KEY=userBBB
SINCE=$RELAY_STATE_DIR/worker-down-since

fake systemctl <<'EOF'
if [[ $1 == is-active ]]; then
  state=inactive
  [[ -f $T/state-$2 ]] && state=$(cat "$T/state-$2")
  echo "$state"
  [[ $state == active ]]
  exit
fi
exit 0
EOF
fake pgrep <<'EOF'
[[ -f $T/session ]]
EOF
fake curl <<<'cat >/dev/null'

run() {
  : >"$CALLS"
  "$WORKER_DIR/relay-failsafe" 2>"$T/err"
}
age() { echo $(($(date +%s) - $1)) >"$SINCE"; }
sends() { grep -c '^curl' "$CALLS" || true; }

echo active >"$T/state-relay-worker.service"
age 7200
run
check "a running worker clears the down mark" test ! -e "$SINCE"
check "a running worker is left alone" not called poweroff

echo failed >"$T/state-relay-worker.service"
run
check "a first sighting of a down worker only records it" test -f "$SINCE"
check "a first sighting does not power off" not called poweroff

age 1700
run
check "a worker down 28 minutes is left alone" not called poweroff

age 1900
touch "$T/session"
run
check "an open session holds the box" not called poweroff
rm "$T/session"

param /relay/lifecycle/keep_awake true
run
check "keep_awake true holds the box" not called poweroff

param /relay/lifecycle/keep_awake false
echo activating >"$T/state-relay-update-code.service"
run
check "an image build in progress is not a down worker" not called poweroff
check "an image build clears the down mark" test ! -e "$SINCE"
rm "$T/state-relay-update-code.service"

age 1900
run
check "a worker down 31 minutes powers the box off" called "systemctl poweroff --no-block"
check "the power off sends one notice" test "$(sends)" -eq 1
check "the power off clears the mark" test ! -e "$SINCE"

age 1900
touch "$SSM/.broken"
run
check "an unreadable keep_awake does not stop the failsafe" called "systemctl poweroff --no-block"

finish
