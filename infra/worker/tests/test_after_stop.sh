#!/usr/bin/env bash
# The after-stop guard powers off for exit status 10 and for nothing else.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

fake systemctl <<'EOF'
[[ $1 == is-active && -f $T/resume-pending ]] && exit 0
[[ $1 == is-active ]] && exit 3
exit 0
EOF
fake systemd-run <<<'exit 0'
fake pgrep <<'EOF'
[[ -f $T/session ]]
EOF

run() {
  : >"$CALLS"
  rm -f "$T/session" "$T/resume-pending"
  env "$@" RELAY_HOLD_SECONDS=300 "$WORKER_DIR/relay-after-stop" 2>"$T/err"
}

run EXIT_CODE=exited EXIT_STATUS=10
check "status 10 powers off without blocking" called "systemctl poweroff --no-block"
check "status 10 does not restart the worker" not called "systemd-run"

for status in 0 2 3 11 130; do
  run EXIT_CODE=exited EXIT_STATUS=$status
  check "status $status does nothing" not called "poweroff"
done

run EXIT_CODE=killed EXIT_STATUS=10
check "a signal death with status 10 does nothing" not called "poweroff"

run
check "a hand run outside systemd does nothing" not called "poweroff"

touch "$T/session"
: >"$CALLS"
env EXIT_CODE=exited EXIT_STATUS=10 RELAY_HOLD_SECONDS=300 "$WORKER_DIR/relay-after-stop" 2>"$T/err"
check "an open session holds the box" not called "poweroff"
check "an open session schedules a restart of the worker" called "systemd-run --quiet --unit=relay-worker-resume --on-active=300 systemctl restart relay-worker.service"
rm -f "$T/session"

param /relay/lifecycle/keep_awake true
run EXIT_CODE=exited EXIT_STATUS=10
check "keep_awake true holds the box" not called "poweroff"
check "keep_awake true schedules a restart" called "systemd-run"

param /relay/lifecycle/keep_awake TRUE
run EXIT_CODE=exited EXIT_STATUS=10
check "keep_awake is case blind" not called "poweroff"

touch "$T/resume-pending"
: >"$CALLS"
env EXIT_CODE=exited EXIT_STATUS=10 "$WORKER_DIR/relay-after-stop" 2>"$T/err"
check "a restart already pending is not scheduled twice" not called "systemd-run"

param /relay/lifecycle/keep_awake false
run EXIT_CODE=exited EXIT_STATUS=10
check "keep_awake false lets it sleep" called "poweroff --no-block"

rm "$SSM/_relay_lifecycle_keep_awake"
run EXIT_CODE=exited EXIT_STATUS=10
check "a missing keep_awake lets it sleep" called "poweroff --no-block"

touch "$SSM/.broken"
run EXIT_CODE=exited EXIT_STATUS=10
check "an unreadable keep_awake holds the box" not called "poweroff"

finish
