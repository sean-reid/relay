#!/usr/bin/env bash
# The notice goes out through the real AWS command line to a local listener that answers like SNS.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

# RELAY_REQUIRE_AWS_CLI=1 turns a skip into a failure, so CI cannot pass without this check.
skip() {
  echo "SKIPPED test_notify_real.sh: $1"
  [[ ${RELAY_REQUIRE_AWS_CLI:-} == 1 ]] && exit 1
  exit 0
}

REAL_AWS=$(PATH=${PATH#"$FAKEBIN":} command -v aws) || skip "the AWS command line is not installed"
"$REAL_AWS" --version 2>&1 | grep -qE '^aws-cli/2\.(1[3-9]|[2-9][0-9])' ||
  skip "the AWS command line is older than 2.13 and ignores AWS_ENDPOINT_URL"

# ssm answers from the parameter files; every other call reaches the real command line.
cat >"$FAKEBIN/aws" <<EOF
#!/bin/bash
if [[ \$1 == ssm ]]; then
  printf '%s\n' "$TOPIC"
  exit 0
fi
exec "$REAL_AWS" "\$@"
EOF
chmod +x "$FAKEBIN/aws"

echo 200 >"$T/status"
python3 -I "$HERE/listener.py" "$T/port" "$T/body" "$T/status" &
LISTENER=$!
disown
trap 'kill $LISTENER 2>/dev/null; rm -rf "$T"' EXIT
for _ in $(seq 1 50); do
  [[ -s $T/port ]] && break
  sleep 0.1
done
[[ -s $T/port ]] || {
  echo "the listener did not start"
  exit 1
}
PORT=$(<"$T/port")
export AWS_ENDPOINT_URL=http://127.0.0.1:$PORT
export AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_EC2_METADATA_DISABLED=true
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null

mkdir -p "$RELAY_DATA/releases/abc123"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"

"$WORKER_DIR/relay-notify" relay-update-code.service 2>"$T/err"
check "the listener received a request" test -s "$T/body"
check "the request is a publish" grep -q 'Action=Publish' "$T/body"
check "the request names the topic" grep -q 'TopicArn=arn%3Aaws%3Asns%3Aeu-west-2%3A123456789012%3Arelay-owner' "$T/body"
check "the request carries the unit name" grep -q 'relay-update-code.service' "$T/body"
check "the request carries the release" grep -q 'release.abc123' "$T/body"
check "the request marks a relay notice" grep -q 'StringValue=notice' "$T/body"
check "the request marks it not urgent" grep -q 'StringValue=false' "$T/body"
check "the request names both attributes" grep -q 'relay.kind' "$T/body"
check "a delivered notice logs nothing" test ! -s "$T/err"

echo 400 >"$T/status"
"$WORKER_DIR/relay-notify" relay-update-os.service 2>"$T/err"
status=$?
check "a refused notice still exits zero" test $status -eq 0
check "a refused notice is logged" grep -q "notice not sent" "$T/err"

finish
