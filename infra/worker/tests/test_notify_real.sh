#!/usr/bin/env bash
# The notice goes out through the real curl, with its config on stdin, to a local listener.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

command -v curl >/dev/null 2>&1 || {
  echo "curl is not installed, skipped"
  exit 0
}

export PUSHOVER_API_TOKEN=tokenSECRET1111 PUSHOVER_USER_KEY=userSECRET2222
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
export RELAY_PUSHOVER_URL=http://127.0.0.1:$PORT/1/messages.json

mkdir -p "$RELAY_DATA/releases/abc123"
ln -s "$RELAY_DATA/releases/abc123" "$RELAY_DATA/current"

"$WORKER_DIR/relay-notify" relay-update-code.service 2>"$T/err"
check "the listener received a request" test -s "$T/body"
check "the request carries the token field" grep -q 'tokenSECRET1111' "$T/body"
check "the request carries the user field" grep -q 'userSECRET2222' "$T/body"
check "the request carries the unit name" grep -q 'relay-update-code.service' "$T/body"
check "the request carries the release" grep -q 'release abc123' "$T/body"
check "a delivered notice logs nothing" test ! -s "$T/err"

echo 400 >"$T/status"
"$WORKER_DIR/relay-notify" relay-update-os.service 2>"$T/err"
status=$?
check "a refused notice still exits zero" test $status -eq 0
check "a refused notice is logged" grep -q "notice not sent" "$T/err"
check "the log line holds no credential" not grep -qE 'SECRET' "$T/err"

finish
