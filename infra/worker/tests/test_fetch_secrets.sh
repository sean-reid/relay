#!/usr/bin/env bash
# The secrets script writes private files, fails on a missing secret, and never shows a value.
# shellcheck disable=SC2012
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_USER=relay RELAY_GROUP=relaygrp

fake install <<'EOF2'
args=()
while (($#)); do
  case $1 in
    -o | -g) shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
exec /usr/bin/install "${args[@]}"
EOF2
fake chown <<<'exit 0'

fake curl <<'EOF2'
case "$*" in
  *"-X PUT"*) echo token-abc ;;
  *meta-data/instance-id) cat >/dev/null; echo i-0123456789abcdef0 ;;
  *) exit 22 ;;
esac
EOF2
export RELAY_BOOT_ID_FILE=$T/boot_id
echo 5b0a1c52-7e5d-4b8c-9d1f-0a2b3c4d5e6f >"$RELAY_BOOT_ID_FILE"

PROVIDER=sk-provider-SECRET-1111
PEM=$'-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKSECRETKEYBODY\n-----END RSA PRIVATE KEY-----'

param /relay/secrets/provider-api-key "$PROVIDER"
param /relay/secrets/github-app-id 424242
param /relay/secrets/github-app-key "$PEM"
param /relay/config/table_name relay-main
param /relay/config/inputs_bucket relay-inputs-abc
param /relay/config/evidence_bucket relay-evidence-abc
param /relay/config/month_limit_usd 40
param /relay/config/region eu-west-2
param "$NOTICE_PARAMETER" "$TOPIC"
param /relay/config/dashboard_url https://dash.example.net
param /relay/config/commit_as 'Sean "S" Reid <sean@example.net>'

run() { "$WORKER_DIR/relay-fetch-secrets" >"$T/out" 2>&1; }
mode() { ls -l "$1" | cut -c1-10; }

run
check "a full set succeeds" test $? -eq 0
check "the env file is mode 0600" test "$(mode "$RELAY_RUN_DIR/env")" = -rw-------
check "the key file is mode 0600" test "$(mode "$RELAY_RUN_DIR/github-app.pem")" = -rw-------
check "the run directory is root:relay 0750" called "install -d -m 0750 -o root -g relaygrp $RELAY_RUN_DIR"
check "the env file is created as relay 0600 before any text goes in" called "install -m 0600 -o relay -g relaygrp /dev/null $RELAY_RUN_DIR/env.new"
check "the key file is created as relay 0600 before any text goes in" called "install -m 0600 -o relay -g relaygrp /dev/null $RELAY_RUN_DIR/github-app.pem.new"
check "nothing is chowned by path" not called "chown"
check "the key file is a regular file" test -f "$RELAY_RUN_DIR/github-app.pem" -a ! -L "$RELAY_RUN_DIR/github-app.pem"
check "the key file holds the key" test "$(cat "$RELAY_RUN_DIR/github-app.pem")" = "$PEM"
check "the env file names the provider key" grep -qx "RELAY_PROVIDER_API_KEY=\"$PROVIDER\"" "$RELAY_RUN_DIR/env"
check "the env file points at the key file" grep -qx "RELAY_GITHUB_APP_KEY_FILE=\"$RELAY_RUN_DIR/github-app.pem\"" "$RELAY_RUN_DIR/env"
check "the env file sets the scratch root" grep -qx "RELAY_WORK=\"$RELAY_DATA/work\"" "$RELAY_RUN_DIR/env"
check "the env file names the machine for the loop lock" grep -qx 'RELAY_HOST_ID="i-0123456789abcdef0"' "$RELAY_RUN_DIR/env"
check "the env file names the boot for the loop lock" grep -qx 'RELAY_BOOT_ID="5b0a1c52-7e5d-4b8c-9d1f-0a2b3c4d5e6f"' "$RELAY_RUN_DIR/env"
check "the metadata token goes on stdin, not an argument" not grep -q token-abc "$CALLS"
check "the env file names the owner topic" grep -qx "RELAY_NOTICE_TOPIC_ARN=\"$TOPIC\"" "$RELAY_RUN_DIR/env"
check "the env file holds no Pushover value" not grep -q PUSHOVER "$RELAY_RUN_DIR/env"
check "the Pushover parameters are never read" not called "pushover"
check "the env file sets the store" grep -qx 'RELAY_TABLE_NAME="relay-main"' "$RELAY_RUN_DIR/env"
check "the env file escapes quotes" grep -qxF 'RELAY_COMMIT_AS="Sean \"S\" Reid <sean@example.net>"' "$RELAY_RUN_DIR/env"
check "the env file holds no private key text" not grep -q BEGIN "$RELAY_RUN_DIR/env"

for secret in "$PROVIDER" MIIBOgIBAAJBAKSECRETKEYBODY; do
  check "the output omits $secret" not grep -q "$secret" "$T/out"
  check "no aws argument holds $secret" not grep -q "$secret" "$CALLS"
done

before=$(cat "$RELAY_RUN_DIR/env")
run
check "a second run succeeds" test $? -eq 0
check "a second run writes the same file" test "$(cat "$RELAY_RUN_DIR/env")" = "$before"
check "a second run leaves no partial file" test "$(ls "$RELAY_RUN_DIR" | wc -l | tr -d ' ')" = 2

# shellcheck disable=SC2016
param /relay/config/commit_as 'Dee $HOME \\path `x` "q" $(id) <d@example.net>'
run
# shellcheck disable=SC2016
check "dollars, backslashes, backticks and quotes are written literally" grep -qxF 'RELAY_COMMIT_AS="Dee $HOME \\\\path `x` \"q\" $(id) <d@example.net>"' "$RELAY_RUN_DIR/env"
param /relay/config/commit_as 'Sean "S" Reid <sean@example.net>'

param /relay/config/table_name $'two\nlines'
before=$(cat "$RELAY_RUN_DIR/env")
run
check "a multi-line value is refused" test $? -ne 0
check "a refused value names its variable" grep -q RELAY_TABLE_NAME "$T/out"
check "a refused value leaves the old env file" test "$(cat "$RELAY_RUN_DIR/env")" = "$before"
param /relay/config/table_name relay-main

rm "$SSM/_relay_config_dashboard_url" "$SSM/_relay_config_commit_as"
run
check "optional parameters may be absent" test $? -eq 0
check "an absent dashboard url is not written" not grep -q RELAY_DASHBOARD_URL "$RELAY_RUN_DIR/env"

for missing in secrets/provider-api-key secrets/github-app-key config/notice_topic_arn config/table_name config/region; do
  file=$SSM/_relay_$(printf %s "$missing" | tr / _)
  saved=$(cat "$file")
  rm "$file"
  rm -f "$RELAY_RUN_DIR/env"
  run
  status=$?
  check "missing $missing fails" test $status -ne 0
  check "missing $missing names it" grep -q "/relay/$missing" "$T/out"
  check "missing $missing writes no env file" test ! -e "$RELAY_RUN_DIR/env"
  printf '%s\n' "$saved" >"$file"
done

file=$SSM/_relay_secrets_provider-api-key
saved=$(cat "$file")
rm "$file"
rm -f "$RELAY_RUN_DIR/env"
run
: >"$CALLS"
"$WORKER_DIR/relay-notify" relay-fetch-secrets.service 2>"$T/err"
check "a failed fetch leaves no env file" test ! -e "$RELAY_RUN_DIR/env"
check "the failed fetch still reaches the owner topic" test "$(notices)" -eq 1
check "the notice names the fetch unit" grep -q 'relay-fetch-secrets.service failed' "$CALLS"
printf '%s\n' "$saved" >"$file"

touch "$SSM/_relay_config_commit_as.error"
rm -f "$RELAY_RUN_DIR/env"
run
check "an unreadable optional parameter fails the unit" test $? -ne 0
check "an unreadable optional parameter names it" grep -q "/relay/config/commit_as" "$T/out"
rm "$SSM/_relay_config_commit_as.error"

touch "$SSM/.broken"
rm -f "$RELAY_RUN_DIR/env"
run
check "an unreadable parameter fails" test $? -ne 0
rm "$SSM/.broken"

echo >"$RELAY_BOOT_ID_FILE"
rm -f "$RELAY_RUN_DIR/env"
run
check "an empty boot id fails" test $? -ne 0
check "an empty boot id writes no env file" test ! -e "$RELAY_RUN_DIR/env"
echo 'bad id;rm' >"$RELAY_BOOT_ID_FILE"
run
check "a malformed boot id fails" test $? -ne 0
echo 5b0a1c52-7e5d-4b8c-9d1f-0a2b3c4d5e6f >"$RELAY_BOOT_ID_FILE"

fake curl <<'EOF2'
case "$*" in
  *"-X PUT"*) echo token-abc ;;
  *meta-data/instance-id) cat >/dev/null; echo 'not an id' ;;
  *) exit 22 ;;
esac
EOF2
rm -f "$RELAY_RUN_DIR/env"
run
check "a malformed instance id fails" test $? -ne 0
check "a malformed instance id writes no env file" test ! -e "$RELAY_RUN_DIR/env"
fake curl <<'EOF2'
case "$*" in
  *"-X PUT"*) echo token-abc ;;
  *meta-data/instance-id) cat >/dev/null ;;
  *) exit 22 ;;
esac
EOF2
run
check "an empty instance id fails" test $? -ne 0

fake curl <<<'exit 7'
rm -f "$RELAY_RUN_DIR/env"
run
check "an unreachable metadata service fails" test $? -ne 0
check "an unreachable metadata service writes no env file" test ! -e "$RELAY_RUN_DIR/env"

finish
