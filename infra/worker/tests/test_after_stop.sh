#!/usr/bin/env bash
# The after-stop guard powers off for a successful exit status 10 and for nothing else.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

param "$NOTICE_PARAMETER" "$TOPIC"

fake systemctl <<'EOF'
[[ $1 == is-active && -f $T/resume-pending ]] && exit 0
[[ $1 == is-active ]] && exit 3
exit 0
EOF
fake systemd-run <<'EOF'
[[ -f $T/run-fails ]] && exit 1
exit 0
EOF
fake pgrep <<'EOF'
[[ -f $T/session ]]
EOF

IDLE=(SERVICE_RESULT=success EXIT_CODE=exited EXIT_STATUS=10)

run() {
  : >"$CALLS"
  rm -f "$T/session" "$T/resume-pending" "$T/run-fails"
  env "$@" RELAY_HOLD_SECONDS=300 "$WORKER_DIR/relay-after-stop" 2>"$T/err"
}
sends() { notices; }

run "${IDLE[@]}"
check "status 10 powers off without blocking" called "systemctl poweroff --no-block"
check "status 10 does not schedule a start" not called "systemd-run"

for status in 0 1 2 3 11 12 130; do
  run SERVICE_RESULT=success EXIT_CODE=exited EXIT_STATUS=$status
  check "status $status does nothing" not called "poweroff"
done

run SERVICE_RESULT=exit-code EXIT_CODE=exited EXIT_STATUS=10
check "a failed result with status 10 does nothing" not called "poweroff"
run SERVICE_RESULT=success EXIT_CODE=killed EXIT_STATUS=10
check "a signal death with status 10 does nothing" not called "poweroff"
run
check "a hand run outside systemd does nothing" not called "poweroff"

touch "$T/session"
: >"$CALLS"
env "${IDLE[@]}" RELAY_HOLD_SECONDS=300 "$WORKER_DIR/relay-after-stop" 2>"$T/err"
check "an open session holds the box" not called "poweroff"
check "a hold collects its transient unit and starts the worker later" called "systemd-run --collect --quiet --unit=relay-worker-resume --on-active=300 systemctl start relay-worker.service"
check "a hold never restarts the worker" not called "systemctl restart"
check "a hold clears a failed earlier transient unit" called "systemctl reset-failed relay-worker-resume.service relay-worker-resume.timer"
rm -f "$T/session"

param /relay/lifecycle/keep_awake true
run "${IDLE[@]}"
check "keep_awake true holds the box" not called "poweroff"
check "keep_awake true schedules a start" called "systemd-run"

param /relay/lifecycle/keep_awake TRUE
run "${IDLE[@]}"
check "keep_awake is case blind" not called "poweroff"

touch "$T/resume-pending"
: >"$CALLS"
env "${IDLE[@]}" "$WORKER_DIR/relay-after-stop" 2>"$T/err"
check "a start already pending is not scheduled twice" not called "systemd-run"
rm -f "$T/resume-pending"

: >"$CALLS"
touch "$T/run-fails"
env "${IDLE[@]}" "$WORKER_DIR/relay-after-stop" 2>"$T/err"
check "a transient unit that cannot be made still keeps the worker going" called "systemctl start --no-block relay-worker.service"
check "a transient unit that cannot be made does not power off" not called "poweroff"
rm -f "$T/run-fails"

param /relay/lifecycle/keep_awake false
run "${IDLE[@]}"
check "keep_awake false lets it sleep" called "poweroff --no-block"

rm "$SSM/_relay_lifecycle_keep_awake"
run "${IDLE[@]}"
check "a missing keep_awake lets it sleep" called "poweroff --no-block"

touch "$SSM/_relay_lifecycle_keep_awake.error"
run "${IDLE[@]}"
check "an unreadable keep_awake holds the box" not called "poweroff"
check "an unreadable keep_awake sends a notice" test "$(sends)" -eq 1
check "the log says the service was unreachable" grep -q "service unreachable" "$T/err"
check "the log counts the failure" grep -q "unreadable 1 of 6" "$T/err"

run "${IDLE[@]}"
check "a second unreadable hold sends no second notice that day" test "$(sends)" -eq 0

rm "$SSM/_relay_lifecycle_keep_awake.error"
touch "$SSM/.denied"
run "${IDLE[@]}"
check "the log says access was denied" grep -q "access denied" "$T/err"
rm "$SSM/.denied"

touch "$SSM/_relay_lifecycle_keep_awake.error"
for n in 4 5; do
  run "${IDLE[@]}"
  check "unreadable hold $n still holds" not called "poweroff"
done
run "${IDLE[@]}"
check "the sixth consecutive unreadable hold powers off" called "poweroff --no-block"

rm "$SSM/_relay_lifecycle_keep_awake.error"
param /relay/lifecycle/keep_awake false
run "${IDLE[@]}"
check "a good read resets the count" test ! -e "$RELAY_STATE_DIR/keep-awake-unreadable.count"

finish
