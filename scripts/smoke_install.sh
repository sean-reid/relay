#!/usr/bin/env bash
# Install a built wheel as a user would and work one scripted run, with no checkout in reach,
# no model and no Docker.
#
#     scripts/smoke_install.sh WHEEL
set -euo pipefail

wheel="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

for name in $(env | awk -F= '/^(RELAY|AWS)_/ {print $1}'); do unset "$name"; done
UV_CACHE_DIR="$(uv cache dir)"
export UV_CACHE_DIR UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin"
export HOME="$work/home" RELAY_ENV_FILE="$work/env" DOCKER_HOST=unix:///var/empty/no-docker
export PATH="$work/bin:$PATH"
mkdir -p "$HOME" "$work/repo"
(umask 077 && : >"$RELAY_ENV_FILE")
cd "$work"

uv tool install --python 3.12 "$wheel"
relay --help >/dev/null
for command in agentctl relay-api relay-cloud relay-controller relay-worker; do
  "$command" --help >/dev/null
done
relay-schema --help >/dev/null

relay skill install --dir "$work/skills"
test -f "$work/skills/handoff/SKILL.md"

# Every module imports and every environment finds the files its image is built from.
# agent_main runs inside a sandbox, with the SDK its image installs.
"$UV_TOOL_DIR/relay-app/bin/python" -I - <<'PY'
import importlib
import os
import pkgutil

from relay_controller.dockerio import IMAGES
from relay_controller.environments import ENVIRONMENTS

site = IMAGES.parents[1]
assert IMAGES.name == "_images", IMAGES
for package in sorted(path.name for path in site.glob("relay_*") if (path / "py.typed").is_file()):
    for found in pkgutil.walk_packages([str(site / package)], f"{package}."):
        if found.name != "relay_worker.agent_main":
            importlib.import_module(found.name)
for spec in ENVIRONMENTS.values():
    print(spec.tag)
assert os.access(IMAGES / "lean" / "relay-lean" / "bin" / "lean", os.X_OK)
PY

git -C repo init --quiet
printf '# example\n' >repo/README.md
git -C repo add README.md
git -C repo -c user.name=smoke -c user.email=smoke@example.com commit --quiet -m "feat: start"
git -C repo remote add origin git@github.com:octo-org/example.git
printf '# example\n\nSay in the README how to use it.\n' >brief.md
cat >spec.yaml <<'YAML'
brief: brief.md
requirements:
  - id: names-usage
    text: The README says how to use it.
tasks:
  - id: readme
    kind: code
    goal: Say in the README how to use it.
    writable_paths: ["README.md"]
    checks: [readme-usage]
checks:
  - id: readme-usage
    argv: [grep, -q, usage, README.md]
    timeout_seconds: 30
    covers: [names-usage]
YAML
cat >script.json <<'JSON'
{"tasks": {"readme": [{"write": {"README.md": "# example\n\nusage: example\n"}}]}}
JSON
relay init spec.yaml --out handoff --repo repo
relay prepare handoff --repo repo
relay submit handoff --store "$work/store" | tee submitted
run="$(awk '/^run /{print $2}' submitted)"
relay dev simulate "$run" --script script.json --store "$work/store"
relay status "$run" --store "$work/store" | tee status
grep -q "next: relay publish" status
if grep -q "uv run" status; then
  echo "an installed relay told its owner to use uv run" >&2
  exit 1
fi

# The cloud commands deploy from the wheel's own files. A stand-in answers the version check, and
# a profile that does not exist stops the command before it could reach AWS.
relay cloud --help >/dev/null
mkdir programs
printf '#!/bin/sh\necho %s\n' "'{\"terraform_version\": \"1.12.4\"}'" >programs/tofu
chmod +x programs/tofu
if AWS_EC2_METADATA_DISABLED=true PATH="$work/programs:$PATH" \
  relay cloud up --profile no-such-profile --region us-west-2 >refused 2>&1; then
  echo "relay cloud up ran with a profile that does not exist" >&2
  exit 1
fi
cat refused
grep -q "no-such-profile" refused
tree=("$HOME"/.relay/cloud/source/*)
for file in infra/platform/versions.tf infra/relay/versions.tf infra/bootstrap/versions.tf \
  scripts/package-api.sh scripts/package-broker.sh uv.lock packages/api/src/relay_api/handler.py \
  packages/broker/src/relay_broker/handler.py dashboard/dist/index.html; do
  test -f "${tree[0]}/$file"
done
echo "smoke install passed"
