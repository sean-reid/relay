#!/usr/bin/env bash
# The host metrics script reads /proc and the data volume and sends every value in one put-metric-data call.
set -uo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
sandbox

export RELAY_PROC=$T/proc
mkdir -p "$RELAY_PROC/pressure"
printf 'MemTotal:        8000000 kB\nMemFree:          100000 kB\nMemAvailable:    2048000 kB\n' >"$RELAY_PROC/meminfo"
printf 'some avg10=0.50 avg60=1.25 avg300=0.10 total=99\nfull avg10=0.00 avg60=0.40 avg300=0.00 total=9\n' >"$RELAY_PROC/pressure/memory"
printf 'some avg10=3.00 avg60=7.50 avg300=2.00 total=99\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' >"$RELAY_PROC/pressure/cpu"
printf 'some avg10=0.00 avg60=0.75 avg300=0.00 total=9\nfull avg10=0.00 avg60=0.30 avg300=0.00 total=0\n' >"$RELAY_PROC/pressure/io"

fake df <<'EOF'
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 100 63 37 63%% /data\n'
EOF
fake aws <<'EOF'
exit 0
EOF

sent() { grep '^aws cloudwatch put-metric-data' "$CALLS"; }
value_of() { sent | tail -1 | python3 -I -c '
import json, re, sys
line = sys.stdin.read()
data = json.loads(re.search(r"--metric-data (\[.*\]) --cli", line).group(1))
print(next((d["Value"] for d in data if d["MetricName"] == sys.argv[1]), "absent"))
' "$1"; }

"$WORKER_DIR/relay-metrics"
check "one call is made per run" test "$(sent | wc -l)" -eq 1
check "the namespace is relay/Worker" grep -q -- '--namespace relay/Worker ' <<<"$(sent)"
check "available memory is sent in bytes" test "$(value_of MemAvailableBytes)" = 2097152000
check "memory some avg60 is sent" test "$(value_of MemorySomeAvg60)" = 1.25
check "memory full avg60 is sent" test "$(value_of MemoryFullAvg60)" = 0.4
check "cpu some avg60 is sent" test "$(value_of CpuSomeAvg60)" = 7.5
check "io some avg60 is sent" test "$(value_of IoSomeAvg60)" = 0.75
check "the data volume's percent used is sent" test "$(value_of DataUsedPercent)" = 63
check "the call is bounded to five seconds" grep -q -- '--cli-connect-timeout 5 --cli-read-timeout 5' <<<"$(sent)"

: >"$CALLS"
rm -r "$RELAY_PROC/pressure"
"$WORKER_DIR/relay-metrics"
check "a kernel without pressure files still sends memory and disk" test "$(value_of MemAvailableBytes)" = 2097152000
check "a kernel without pressure files sends no pressure values" test "$(value_of CpuSomeAvg60)" = absent
check "a kernel without pressure files still sends the disk" test "$(value_of DataUsedPercent)" = 63

: >"$CALLS"
printf 'MemTotal: 8000000 kB\n' >"$RELAY_PROC/meminfo"
"$WORKER_DIR/relay-metrics" 2>/dev/null
check "a meminfo without MemAvailable fails" test $? -ne 0
check "a meminfo without MemAvailable sends nothing" test "$(sent | wc -l)" -eq 0

check "the timer runs the service" grep -qx 'ExecStart=/usr/local/sbin/relay-metrics' "$WORKER_DIR/relay-metrics.service"
check "the timer fires every minute" grep -qx 'OnUnitActiveSec=60' "$WORKER_DIR/relay-metrics.timer"

: >"$CALLS"
printf 'MemTotal: 8000000 kB\nMemAvailable: 2048000 kB\n' >"$RELAY_PROC/meminfo"
fake aws <<'EOF2'
exit 255
EOF2
"$WORKER_DIR/relay-metrics" 2>/dev/null
check "a failed put exits non-zero" test $? -ne 0

: >"$CALLS"
fake aws <<'EOF2'
exit 0
EOF2
fake curl <<'EOF2'
exit 22
EOF2
(
  unset AWS_REGION AWS_DEFAULT_REGION
  "$WORKER_DIR/relay-metrics" 2>/dev/null
)
check "a failed region lookup exits non-zero" test $? -ne 0
check "a failed region lookup sends nothing" test "$(sent | wc -l)" -eq 0

# shellcheck disable=SC2016
namespace_in() { sed -n 's/^NAMESPACE=\${RELAY_METRICS_NAMESPACE:-\(.*\)}$/\1/p' "$WORKER_DIR/relay-metrics"; }
tf_namespace=$(sed -n 's/^ *worker_metrics_namespace = "\(.*\)"$/\1/p' "$REPO_ROOT/infra/relay/worker_host_alarms.tf")
check "the script's namespace is the Terraform local" test "$(namespace_in)" = "$tf_namespace" -a -n "$tf_namespace"
check "both alarms use the Terraform local" test "$(grep -c 'namespace           = local.worker_metrics_namespace' "$REPO_ROOT/infra/relay/worker_host_alarms.tf")" -eq 2
check "the role's condition uses the Terraform local" grep -q 'values   = \[local.worker_metrics_namespace\]' "$REPO_ROOT/infra/relay/worker_iam.tf"

exit "$FAILED"
