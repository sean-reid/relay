#!/usr/bin/env bash
# The metadata block adds one DROP rule at the top of DOCKER-USER, once, and fails when Docker's chain is missing.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

fake iptables <<'EOF2'
[[ -f $T/no-chain ]] && exit 1
case $1 in
  -C) [[ -f $T/rule ]] ;;
  -I) echo "$*" >>"$T/rule" ;;
  *) exit 2 ;;
esac
EOF2

run() { "$WORKER_DIR/relay-imds-block" >"$T/out" 2>&1; }

run
check "the first run succeeds" test $? -eq 0
check "it inserts at position 1 of DOCKER-USER" called "iptables -I DOCKER-USER 1 -d 169.254.169.254 -j DROP"
: >"$CALLS"
run
check "a second run succeeds" test $? -eq 0
check "a second run adds nothing" not called "iptables -I"
check "two runs leave one DROP rule" test "$(grep -c -- '-j DROP' "$T/rule")" -eq 1
rm "$T/rule"
touch "$T/no-chain"
run
check "a missing chain fails the unit" test $? -ne 0
finish
