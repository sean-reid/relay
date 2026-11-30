#!/usr/bin/env bash
# The secrets script writes private files, fails on a missing secret, and never shows a value.
# shellcheck disable=SC2012
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_USER RELAY_GROUP
RELAY_USER=$(id -un)
RELAY_GROUP=$(id -gn)

PROVIDER=sk-provider-SECRET-1111
PUSHOVER_TOKEN=tokenSECRET2222
PUSHOVER_USER=userSECRET3333
PEM=$'-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKSECRETKEYBODY\n-----END RSA PRIVATE KEY-----'

param /relay/secrets/provider-api-key "$PROVIDER"
param /relay/secrets/github-app-id 424242
param /relay/secrets/pushover-api-token "$PUSHOVER_TOKEN"
param /relay/secrets/pushover-user-key "$PUSHOVER_USER"
param /relay/secrets/github-app-key "$PEM"
param /relay/config/table_name relay-main
param /relay/config/inputs_bucket relay-inputs-abc
param /relay/config/evidence_bucket relay-evidence-abc
param /relay/config/month_limit_usd 40
param /relay/config/region eu-west-2
param /relay/config/dashboard_url https://dash.example.net
param /relay/config/commit_as 'Sean "S" Reid <sean@example.net>'

run() { "$WORKER_DIR/relay-fetch-secrets" >"$T/out" 2>&1; }
mode() { ls -l "$1" | cut -c1-10; }
owner() { ls -l "$1" | awk '{print $3}'; }

run
check "a full set succeeds" test $? -eq 0
check "the env file is mode 0600" test "$(mode "$RELAY_RUN_DIR/env")" = -rw-------
check "the key file is mode 0600" test "$(mode "$RELAY_RUN_DIR/github-app.pem")" = -rw-------
check "the env file is owned by the relay user" test "$(owner "$RELAY_RUN_DIR/env")" = "$RELAY_USER"
check "the key file is owned by the relay user" test "$(owner "$RELAY_RUN_DIR/github-app.pem")" = "$RELAY_USER"
check "the key file is a regular file" test -f "$RELAY_RUN_DIR/github-app.pem" -a ! -L "$RELAY_RUN_DIR/github-app.pem"
check "the key file holds the key" test "$(cat "$RELAY_RUN_DIR/github-app.pem")" = "$PEM"
check "the env file names the provider key" grep -qx "RELAY_PROVIDER_API_KEY=\"$PROVIDER\"" "$RELAY_RUN_DIR/env"
check "the env file points at the key file" grep -qx "RELAY_GITHUB_APP_KEY_FILE=\"$RELAY_RUN_DIR/github-app.pem\"" "$RELAY_RUN_DIR/env"
check "the env file sets the scratch root" grep -qx "RELAY_WORK=\"$RELAY_DATA/work\"" "$RELAY_RUN_DIR/env"
check "the env file sets the store" grep -qx 'RELAY_TABLE_NAME="relay-main"' "$RELAY_RUN_DIR/env"
check "the env file escapes quotes" grep -qxF 'RELAY_COMMIT_AS="Sean \"S\" Reid <sean@example.net>"' "$RELAY_RUN_DIR/env"
check "the env file holds no private key text" not grep -q BEGIN "$RELAY_RUN_DIR/env"

for secret in "$PROVIDER" "$PUSHOVER_TOKEN" "$PUSHOVER_USER" MIIBOgIBAAJBAKSECRETKEYBODY; do
  check "the output omits $secret" not grep -q "$secret" "$T/out"
  check "no aws argument holds $secret" not grep -q "$secret" "$CALLS"
done

before=$(cat "$RELAY_RUN_DIR/env")
run
check "a second run succeeds" test $? -eq 0
check "a second run writes the same file" test "$(cat "$RELAY_RUN_DIR/env")" = "$before"
check "a second run leaves no partial file" test "$(ls "$RELAY_RUN_DIR" | wc -l | tr -d ' ')" = 2

rm "$SSM/_relay_config_dashboard_url" "$SSM/_relay_config_commit_as"
run
check "optional parameters may be absent" test $? -eq 0
check "an absent dashboard url is not written" not grep -q RELAY_DASHBOARD_URL "$RELAY_RUN_DIR/env"

for missing in secrets/provider-api-key secrets/github-app-key secrets/pushover-user-key config/table_name config/region; do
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

touch "$SSM/.broken"
rm -f "$RELAY_RUN_DIR/env"
run
check "an unreadable parameter fails" test $? -ne 0

finish
