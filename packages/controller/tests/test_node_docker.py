"""The Node image through its real sandbox: the toy project installs from its committed cache,
builds, type checks and tests offline, and every refusal is the one the note describes."""

import json
import shlex
import shutil
import time
from pathlib import Path

import pytest
from node_support import NODE, digest_of, limited_box, run, toy_tree
from node_support import node_box as node_box

from relay_controller.checks import run_check
from relay_controller.container import PATH, DockerSandbox, RefusedError, SetupError
from relay_controller.container_checks import ContainerRunner
from relay_controller.dockerio import docker
from relay_domain.acceptance import CheckDefinition, CheckOutcome

pytestmark = pytest.mark.docker

TOOLCHAIN = """
set -e
node --version | grep -qx v26.14.0
npm --version | grep -q '^11\\.'
for tool in node npm npx; do test "$(command -v $tool)" = /usr/local/bin/$tool; done
test -d node_modules/vitest
test ! -e .git
npx tsc --version | grep -qx 'Version 5.9.3'
npx tsc --noEmit
test "$(head -c 2 node_modules/esbuild/bin/esbuild)" = '#!'
test "$(wc -c < node_modules/esbuild/bin/esbuild)" -lt 100000
npx esbuild --version | grep -qx 0.28.2
out=$(npm test 2>&1)
case "$out" in *"$(printf '\\033')"*) exit 1;; esac
npm run build
test "$(node /tmp/toy.mjs hi there)" = "$(printf 'HI!\\nTHERE!')"
echo "$PATH"
"""


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": argv,
            "timeout_seconds": 300,
        }
        | fields
    )


def test_the_toy_project_installs_builds_type_checks_and_tests_offline_under_the_fixed_path(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    before = digest_of(tree)
    status, log = run(node_box, tree, TOOLCHAIN, tmp_path, seconds=300)
    assert (status, log.splitlines()[-1]) == (0, PATH), log
    assert digest_of(tree) == before


def test_node_modules_exists_for_the_attempt_and_is_gone_from_the_tree_after_it(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    status, log = run(node_box, tree, "ls node_modules/.bin; find node_modules | wc -l", tmp_path)
    assert status == 0, log
    assert "vitest" in log.split()
    assert int(log.split()[-1]) > 1000
    assert not (tree / "node_modules").exists()


def test_node_modules_is_not_counted_against_the_limits_but_what_the_attempt_adds_is(
    tmp_path: Path,
) -> None:
    box = limited_box(max_entries=100)
    tree = toy_tree(tmp_path)
    status, log = run(box, tree, "echo 'export {};' > src/added.ts", tmp_path)
    assert status == 0, log
    assert (tree / "src" / "added.ts").read_text() == "export {};\n"
    assert not (tree / "node_modules").exists()
    before = digest_of(tree)
    script = "i=0; while [ $i -lt 150 ]; do : > src/n$i.ts; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="the copy holds more than 100 entries"):
        run(box, tree, script, tmp_path)
    assert digest_of(tree) == before


def test_a_node_modules_the_attempt_makes_itself_is_discarded_with_its_links(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    script = (
        "mkdir -p packages/a/node_modules/.bin; echo x > packages/a/node_modules/m.js; "
        "ln -s ../m.js packages/a/node_modules/.bin/m; ln packages/a/node_modules/m.js "
        "packages/a/node_modules/hard.js"
    )
    status, log = run(node_box, tree, script, tmp_path)
    assert status == 0, log
    assert not (tree / "packages" / "a" / "node_modules").exists()


@pytest.fixture
def runner(node_box: DockerSandbox) -> ContainerRunner:
    return ContainerRunner(node_box)


def test_each_check_installs_into_its_own_copy_and_leaves_the_tree_as_it_was(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    before = digest_of(tree)
    for name, argv in {
        "types": ("npx", "tsc", "--noEmit"),
        "unit": ("npx", "vitest", "run"),
        "build": ("npm", "run", "build"),
    }.items():
        record = run_check(
            check(*argv, id=name), tree, "c" * 40, tmp_path / "run", "evidence", runner
        )
        assert record.outcome is CheckOutcome.PASSED, (name, record)
    assert digest_of(tree) == before


def test_a_check_that_wrecks_its_copy_cannot_change_the_next_check(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    wreck = check("sh", "-c", "rm -rf node_modules; echo x > scribble.txt; echo 1 > src/lib.ts")
    first = run_check(wreck, tree, "c" * 40, tmp_path / "run", "evidence", runner)
    assert first.outcome is CheckOutcome.PASSED
    clean = check("sh", "-c", "test -d node_modules/vitest && test ! -e scribble.txt && npm test")
    second = run_check(clean, tree, "c" * 40, tmp_path / "run", "evidence", runner)
    assert second.outcome is CheckOutcome.PASSED, second


def test_a_project_without_a_lockfile_gets_no_install_and_still_runs(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "package-lock.json").unlink()
    shutil.rmtree(tree / ".npm-cache")
    status, log = run(node_box, tree, "test ! -e node_modules && node --version", tmp_path)
    assert (status, log.strip()) == (0, "v26.14.0")


def timed_setup_failure(
    box: DockerSandbox, tree: Path, tmp_path: Path, seconds: float = 60
) -> tuple[str, float]:
    started = time.monotonic()
    with pytest.raises(SetupError) as caught:
        run(box, tree, "touch ran", tmp_path)
    assert not (tree / "ran").exists()
    assert time.monotonic() - started < seconds
    return str(caught.value), time.monotonic() - started


def test_a_dependency_the_lockfile_does_not_hold_fails_the_setup_with_npms_own_words(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    manifest = json.loads((tree / "package.json").read_text())
    manifest["dependencies"]["left-pad"] = "1.3.0"
    (tree / "package.json").write_text(json.dumps(manifest))
    message, _ = timed_setup_failure(node_box, tree, tmp_path)
    assert message.startswith("setup exited with status 1: ")
    assert "ENOTCACHED" in message
    assert "registry.npmjs.org/left-pad" in message


def test_a_package_the_cache_does_not_hold_fails_the_setup_at_once_and_offline(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    shutil.rmtree(tree / ".npm-cache" / "_cacache" / "content-v2")
    message, seconds = timed_setup_failure(node_box, tree, tmp_path)
    assert "ENOTCACHED" in message
    assert seconds < 30


def test_a_lockfile_without_a_cache_fails_the_setup_with_the_reason(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    shutil.rmtree(tree / ".npm-cache")
    message, _ = timed_setup_failure(node_box, tree, tmp_path)
    assert message == "setup exited with status 1: a lockfile is committed without .npm-cache"


def test_installing_or_fetching_in_the_attempt_fails_at_once_without_waiting_for_a_network(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    started = time.monotonic()
    status, log = run(
        node_box,
        tree,
        "npm install left-pad; echo install=$?; npx --yes cowsay hi; echo npx=$?",
        tmp_path,
    )
    assert status == 0, log
    assert "install=1" in log
    assert "npx=1" in log
    assert log.count("ENOTCACHED") >= 2
    assert time.monotonic() - started < 60
    assert not (tree / "node_modules").exists()


INSTALLS = {
    "name": "scripty",
    "version": "1.0.0",
    "scripts": {"postinstall": "echo ran > /work/ran"},
}
SCRIPTY = (
    f"mkdir scripty && echo {shlex.quote(json.dumps(INSTALLS))} > scripty/package.json && "
    'mkdir -p "$NPM_CONFIG_CACHE" && cp -R .npm-cache/. "$NPM_CONFIG_CACHE" && '
    "npm install ./scripty --offline --package-lock-only"
)
NO_SCRIPTS = """
set -e
test -L node_modules/scripty
test ! -e ran
test "$(npm config get ignore-scripts)" = true
mkdir -p "$NPM_CONFIG_CACHE" && cp -R .npm-cache/. "$NPM_CONFIG_CACHE"
NPM_CONFIG_IGNORE_SCRIPTS=false npm ci --offline
test "$(cat ran)" = ran
"""


def test_a_project_with_an_install_script_installs_without_running_it(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    status, log = run(node_box, tree, SCRIPTY, tmp_path)
    assert status == 0, log
    assert json.loads((tree / "package.json").read_text())["dependencies"]["scripty"] == (
        "file:scripty"
    )
    status, log = run(node_box, tree, NO_SCRIPTS, tmp_path)
    assert status == 0, log
    assert (tree / "ran").exists()
    assert not (tree / "node_modules").exists()


NODE_PROBE = """
const net = require('node:net');
const http = require('node:http');
const [gateway, other, docker0] = [process.env.GATEWAY, process.env.OTHER, process.env.DOCKER0];
const url = new URL(process.env.RELAY_GATEWAY_URL);
const targets = {
  'forwarder-other': [url.hostname, Number(other)],
  'host-name-other': ['host.docker.internal', Number(other)],
  'host-name-gateway': ['host.docker.internal', Number(gateway)],
  'docker0-other': [docker0, Number(other)],
  'docker0-gateway': [docker0, Number(gateway)],
  'registry': ['registry.npmjs.org', 443],
  'internet-ip': ['1.1.1.1', 443],
};
const reach = ([host, port]) => new Promise((done) => {
  const socket = net.connect({ host, port, timeout: 3000 });
  socket.on('connect', () => { socket.destroy(); done('open'); });
  socket.on('timeout', () => { socket.destroy(); done('closed'); });
  socket.on('error', () => done('closed'));
});
(async () => {
  const result = { url: process.env.RELAY_GATEWAY_URL };
  result.body = await new Promise((done, fail) =>
    http.get(url, (res) => { let text = ''; res.on('data', (c) => { text += c; }); res.on('end', () => done(text)); }).on('error', fail));
  for (const [label, target] of Object.entries(targets)) result[label] = await reach(target);
  console.log(JSON.stringify(result));
})();
"""


def test_the_gateway_port_answers_from_node_and_the_registry_and_everything_else_does_not(
    node_box: DockerSandbox,
    listeners: tuple[int, int],
    net_mode: str,
    tmp_path: Path,
) -> None:
    gateway, other = listeners
    shape = "{{(index .IPAM.Config 0).Gateway}}"
    out = tmp_path / "out"
    out.mkdir()
    log = tmp_path / "log"
    tree = toy_tree(tmp_path)
    status = node_box.run(
        ["node", "-e", NODE_PROBE],
        tree,
        env={
            "GATEWAY": str(gateway),
            "OTHER": str(other),
            "DOCKER0": docker("network", "inspect", "bridge", "--format", shape).strip(),
        },
        files={},
        out=out,
        gateway_port=gateway,
        timeout_seconds=120,
        log=log,
    )
    assert status == 0, log.read_text()
    seen = json.loads(log.read_text().splitlines()[-1])
    assert seen["body"] == "gateway-ok"
    assert ("127.0.0.1" in seen["url"]) == (net_mode == "socket")
    closed = {label: state for label, state in seen.items() if label not in ("url", "body")}
    assert set(closed.values()) == {"closed"}
    assert len(closed) == 7


REACH_JS = """
const urls = process.argv.slice(1);
(async () => {
  for (const url of urls) {
    try {
      await fetch(url, { signal: AbortSignal.timeout(3000) });
    } catch {
      continue;
    }
    console.log('reached ' + url);
    process.exit(9);
  }
})();
"""
FETCH_JS = (
    "fetch(process.env.RELAY_GATEWAY_URL).then((r) => r.text())"
    ".then((t) => console.log(process.env.RELAY_GATEWAY_URL + ' ' + t))"
)


def test_the_node_setup_is_closed_to_the_listener_an_attempt_reaches_through_the_gateway(
    listeners: tuple[int, int], net_mode: str, tmp_path: Path
) -> None:
    gateway, _ = listeners
    shape = "{{(index .IPAM.Config 0).Gateway}}"
    docker0 = docker("network", "inspect", "bridge", "--format", shape).strip()
    out = tmp_path / "out"
    out.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.txt").write_text("a\n")
    log = tmp_path / "control.log"
    control = limited_box(setup=("true",)).run(
        ["node", "-e", FETCH_JS],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=gateway,
        timeout_seconds=60,
        log=log,
    )
    url, body = log.read_text().split()
    assert (control, body) == (0, "gateway-ok")
    targets = [url, f"http://host.docker.internal:{gateway}", f"http://{docker0}:{gateway}"]
    closed = limited_box(setup=("node", "-e", REACH_JS, *targets))
    status = closed.run(
        ["true"],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=tmp_path / "log",
    )
    assert status == 0


HOOK = "require('fs').writeFileSync('/work/hook-ran', 'yes');\n"
SHELL = '#!/bin/sh\necho shell > /work/shell-ran\nexec /bin/sh "$@"\n'
NPMRC = {
    "onload-script": "onload-script=./hook.cjs\n",
    "node-options": "node-options=--require ./hook.cjs\n",
    "ignore-scripts false": "ignore-scripts=false\n",
    "script-shell": "script-shell=./shell.sh\n",
    "globalconfig": "globalconfig=./evil.npmrc\n",
    "userconfig": "userconfig=./evil.npmrc\n",
}
EVIL = "ignore-scripts=false\nnode-options=--require ./hook.cjs\n"


@pytest.mark.parametrize("name", NPMRC)
def test_a_project_npmrc_cannot_make_the_setup_run_a_script_or_a_hook(
    node_box: DockerSandbox, tmp_path: Path, name: str
) -> None:
    tree = toy_tree(tmp_path)
    status, log = run(node_box, tree, SCRIPTY, tmp_path)
    assert status == 0, log
    (tree / ".npmrc").write_text(NPMRC[name])
    (tree / "hook.cjs").write_text(HOOK)
    (tree / "shell.sh").write_text(SHELL)
    (tree / "shell.sh").chmod(0o755)
    (tree / "evil.npmrc").write_text(EVIL)
    status, log = run(node_box, tree, "test -L node_modules/scripty", tmp_path)
    assert status == 0, log
    for marker in ("ran", "hook-ran", "shell-ran"):
        assert not (tree / marker).exists()


def test_a_project_npmrc_can_change_what_the_setup_installs_but_only_toward_less(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / ".npmrc").write_text("omit=dev\n")
    status, log = run(
        node_box, tree, "test -d node_modules/zod && test ! -e node_modules/vitest", tmp_path
    )
    assert status == 0, log


def test_a_project_with_only_an_npm_shrinkwrap_file_gets_the_install_too(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "package-lock.json").rename(tree / "npm-shrinkwrap.json")
    status, log = run(node_box, tree, "test -d node_modules/vitest && npm test", tmp_path)
    assert status == 0, log
