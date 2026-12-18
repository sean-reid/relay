# Helpers shared by the relay host scripts; sourced, never run.

RELAY_STATE_DIR=${RELAY_STATE_DIR:-/var/lib/relay}
RELAY_RUN_DIR=${RELAY_RUN_DIR:-/run/relay}
RELAY_DATA=${RELAY_DATA:-/data/relay}
NOTICE_TOPIC_PARAMETER=/relay/config/notice_topic_arn

log() { printf '%s: %s\n' "${0##*/}" "$*" >&2; }

die() {
  log "$*"
  exit 1
}

take_lock() {
  command -v flock >/dev/null 2>&1 || return 0
  exec 9>"$1"
  flock -n 9 || {
    log "another run holds $1"
    exit 0
  }
}

# Prints one instance metadata value, for example placement/region or instance-id.
imds_get() {
  local base=http://169.254.169.254/latest token
  token=$(curl -fsS --max-time 3 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token") || return 1
  printf 'X-aws-ec2-metadata-token: %s\n' "$token" |
    curl -fsS --max-time 3 -H @- "$base/meta-data/$1"
}

aws_region() {
  [[ -z ${AWS_REGION:-} ]] || return 0
  AWS_REGION=$(imds_get placement/region) || return 1
  export AWS_REGION AWS_DEFAULT_REGION=$AWS_REGION
}

# Prints the parameter's value. Status 3 when it does not exist, 4 when access is denied,
# 1 on any other failure.
ssm_get() {
  local value errors rc=0
  aws_region || return 1
  errors=$(mktemp)
  value=$(aws ssm get-parameter --name "$1" --with-decryption --query Parameter.Value --output text --cli-connect-timeout 5 --cli-read-timeout 5 2>"$errors") || rc=$?
  if ((rc != 0)); then
    if grep -q ParameterNotFound "$errors"; then
      rc=3
    elif grep -qE 'AccessDenied|UnauthorizedOperation' "$errors"; then
      rc=4
    else
      rc=1
    fi
    rm -f "$errors"
    return "$rc"
  fi
  rm -f "$errors"
  printf '%s\n' "$value"
}

# Publishes one notice to the owner topic, which forwards it to the phone. The topic comes from its
# own parameter, not the environment file, so a notice goes out even when the secrets fetch failed.
# The parameter read and the publish together take at most NOTICE_SECONDS; a stalled network ends
# the attempt, never the caller. The region is the topic's own, the fourth field of its ARN.
send_notice() {
  local title=$1 message=$2
  export -f publish_notice ssm_get aws_region imds_get log
  export NOTICE_TOPIC_PARAMETER
  if command -v timeout >/dev/null 2>&1; then
    # shellcheck disable=SC2016
    timeout -k 2 "${RELAY_NOTICE_SECONDS:-8}" bash -c 'publish_notice "$@"' publish "$title" "$message" || log "notice not sent"
  else
    publish_notice "$title" "$message" || log "notice not sent"
  fi
  return 0
}

publish_notice() {
  local title=$1 message=$2 arn region
  aws_region || true
  arn=$(ssm_get "$NOTICE_TOPIC_PARAMETER") || {
    log "no notice topic, notice not sent"
    return 0
  }
  region=$(printf %s "$arn" | cut -d: -f4)
  aws sns publish --region "$region" --topic-arn "$arn" --subject "$title" --message "$message" \
    --message-attributes '{"relay.kind":{"DataType":"String","StringValue":"notice"},"relay.urgent":{"DataType":"String","StringValue":"false"}}' \
    --cli-connect-timeout 5 --cli-read-timeout 5 --output text --query MessageId >/dev/null
}

# Percent of the data volume in use, as df reports it.
used_percent() { df -P "${RELAY_DATA_MOUNT:-/data}" | awk 'NR == 2 { sub("%", "", $5); print $5 }'; }

current_release() {
  local target
  target=$(readlink "$RELAY_DATA/current" 2>/dev/null) || return 0
  printf '%s\n' "${target##*/}"
}

# Runs the command under timeout when it exists, killing it 30 s after the TERM.
bounded() {
  local seconds=$1
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 30 "$seconds" "$@"
  else
    "$@"
  fi
}

# Status 0 when any named unit is active, starting, reloading or stopping.
any_active() {
  local unit state
  for unit in "$@"; do
    state=$(systemctl is-active "$unit" 2>/dev/null || true)
    case $state in active | activating | reloading | deactivating) return 0 ;; esac
  done
  return 1
}

session_open() { pgrep -f ssm-session-worker >/dev/null 2>&1; }

KEEP_AWAKE_PARAMETER=/relay/lifecycle/keep_awake
KEEP_AWAKE_KIND=

# Status 0 when keep_awake is true, 1 when it is not or does not exist, 2 when it cannot be read
# (KEEP_AWAKE_KIND then says whether access was denied or the service was unreachable).
# shellcheck disable=SC2034
keep_awake_read() {
  local value rc=0
  value=$(ssm_get "$KEEP_AWAKE_PARAMETER") || rc=$?
  case $rc in
    0)
      if [[ $(printf %s "$value" | tr "[:upper:]" "[:lower:]") == true ]]; then return 0; fi
      return 1
      ;;
    3) return 1 ;;
    4) KEEP_AWAKE_KIND="access denied" ;;
    *) KEEP_AWAKE_KIND="service unreachable" ;;
  esac
  return 2
}
