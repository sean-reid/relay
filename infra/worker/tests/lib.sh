# Helpers for the host script tests; sourced by each test_*.sh.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORKER_DIR=$(dirname "$HERE")
REPO_ROOT=$(cd "$WORKER_DIR/../.." && pwd)
FAILED=0

# A scratch tree under .relay and a PATH whose first entry holds the fakes.
sandbox() {
  mkdir -p "$REPO_ROOT/.relay"
  T=$(mktemp -d "$REPO_ROOT/.relay/hosttest.XXXXXX")
  FAKEBIN=$T/bin
  CALLS=$T/calls.log
  SSM=$T/ssm
  mkdir -p "$FAKEBIN" "$SSM"
  : >"$CALLS"
  PATH=$FAKEBIN:$PATH
  export PATH CALLS SSM T
  export RELAY_LIB=$WORKER_DIR
  export RELAY_STATE_DIR=$T/state RELAY_RUN_DIR=$T/run RELAY_DATA=$T/data
  export AWS_REGION=eu-west-2
  mkdir -p "$RELAY_STATE_DIR" "$RELAY_RUN_DIR" "$RELAY_DATA"
  trap 'rm -rf "$T"' EXIT
  fake_aws
}

# Writes an executable into FAKEBIN that logs its name and arguments to CALLS, then runs stdin's body.
fake() {
  {
    # shellcheck disable=SC2016
    printf '#!/bin/bash\necho "%s $*" >>"$CALLS"\n' "$1"
    cat
  } >"$FAKEBIN/$1"
  chmod +x "$FAKEBIN/$1"
}

fake_aws() {
  cat >"$FAKEBIN/aws" <<'EOF'
#!/bin/bash
echo "aws $*" >>"$CALLS"
if [[ " $* " != *" --region "* && -z ${AWS_REGION:-}${AWS_DEFAULT_REGION:-} ]]; then
  echo "You must specify a region. You can also configure your region by running aws configure." >&2
  exit 253
fi
if [[ $1 == sns && $2 == publish ]]; then
  [[ -f $SSM/.sns-slow ]] && sleep 30
  if [[ -f $SSM/.sns-broken ]]; then
    echo "Could not connect to the endpoint URL" >&2
    exit 255
  fi
  echo message-id
  exit 0
fi
[[ $1 == ssm && $2 == get-parameter ]] || exit 2
name=$4
file=$SSM/$(printf %s "$name" | tr / _)
if [[ -f $SSM/.broken || -f $file.error ]]; then
  echo "Could not connect to the endpoint URL" >&2
  exit 255
fi
if [[ -f $SSM/.denied ]]; then
  echo "An error occurred (AccessDeniedException) when calling the GetParameter operation" >&2
  exit 254
fi
if [[ -f $file ]]; then
  cat "$file"
  exit 0
fi
echo "An error occurred (ParameterNotFound) when calling the GetParameter operation: $name" >&2
exit 254
EOF
  chmod +x "$FAKEBIN/aws"
}

# shellcheck disable=SC2034
TOPIC=arn:aws:sns:eu-west-2:123456789012:relay-owner
# shellcheck disable=SC2034
NOTICE_PARAMETER=/relay/config/notice_topic_arn

# The number of notices published so far.
notices() { grep -c '^aws sns publish' "$CALLS" || true; }

param() { printf '%s\n' "$2" >"$SSM/$(printf %s "$1" | tr / _)"; }

called() { grep -q -- "$1" "$CALLS"; }

check() {
  local what=$1
  shift
  if "$@"; then
    printf 'ok   %s\n' "$what"
  else
    printf 'FAIL %s\n' "$what"
    FAILED=1
  fi
}

not() { ! "$@"; }

finish() { exit "$FAILED"; }
