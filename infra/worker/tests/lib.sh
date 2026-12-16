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
if [[ $1 == ecr && $2 == get-login-password ]]; then
  echo registry-token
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

# A flock that really locks: `flock [-n] [-E code] FD` and `flock [-n] [-E code] FILE COMMAND...`.
fake_flock() {
  cat >"$FAKEBIN/flock" <<'EOF'
#!/bin/bash
nb=0
code=1
while [[ ${1:-} == -* ]]; do
  case $1 in
    -n) nb=1 ;;
    -E)
      code=$2
      shift
      ;;
  esac
  shift
done
exec python3 -I -c '
import fcntl, os, subprocess, sys
nb, code, target, *cmd = sys.argv[1:]
fd = int(target) if target.isdigit() else os.open(target, os.O_CREAT | os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nb == "1" else 0))
except OSError:
    sys.exit(int(code))
sys.exit(0 if target.isdigit() else subprocess.run(cmd).returncode)
' "$nb" "$code" "$@"
EOF
  chmod +x "$FAKEBIN/flock"
}

# A runuser that records the user and runs the command with RUNAS set to it.
fake_runuser() {
  cat >"$FAKEBIN/runuser" <<'EOF'
#!/bin/bash
echo "runuser $*" >>"$CALLS"
[[ $1 == -u && $3 == -- ]] || exit 2
export RUNAS=$2
shift 3
exec "$@"
EOF
  chmod +x "$FAKEBIN/runuser"
}

# An empty bare repo at $ORIGIN and a work tree at $SRC for `release` to commit from.
origin_repo() {
  git init --quiet --bare "$ORIGIN"
  git --git-dir="$ORIGIN" config uploadpack.allowAnySHA1InWant true
  mkdir -p "$SRC/images/lean"
  N=0
}

# Commits $SRC's files to the origin's main and tags the commit. Built with fast-import so the
# fixture needs no identity configuration.
release() {
  local file n=$((N += 1))
  {
    printf 'commit refs/heads/main\nmark :%s\ncommitter t <t@example.invalid> %s +0000\ndata 4\nrel\n' "$n" "$((1700000000 + n))"
    ((n == 1)) || printf 'from refs/heads/main^0\n'
    printf 'deleteall\n'
    while IFS= read -r file; do
      printf 'M 100644 inline %s\ndata %s\n' "$file" "$(wc -c <"$SRC/$file" | tr -d ' ')"
      cat "$SRC/$file"
      printf '\n'
    done < <(cd "$SRC" && find . -type f | sed 's|^\./||' | sort)
    printf 'reset refs/tags/%s\nfrom :%s\n\n' "$1" "$n"
  } | git --git-dir="$ORIGIN" fast-import --quiet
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
