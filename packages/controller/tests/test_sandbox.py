import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox, RefusedError, SandboxError, bind_address
from relay_controller.dockerio import docker

pytestmark = pytest.mark.docker

Run = Callable[..., tuple[int | None, str]]


def leftovers() -> list[str]:
    containers = docker("ps", "--all", "--quiet", "--filter", "label=relay.sandbox=1")
    networks = docker("network", "ls", "--quiet", "--filter", "label=relay.sandbox=1")
    return [*containers.split(), *networks.split()]


@pytest.fixture
def sandbox(docker_image: str) -> Iterator[DockerSandbox]:
    yield DockerSandbox(docker_image)
    assert leftovers() == []


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "api.txt").write_text("nothing yet\n")
    (root / "README.md").write_text("# demo\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    (root / "link").symlink_to("src/api.txt")
    (root / ".git").write_text("gitdir: /elsewhere\n")
    return root


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


@pytest.fixture
def run(sandbox: DockerSandbox, tree: Path, out: Path, tmp_path: Path) -> Run:
    def go(script: str, **options: object) -> tuple[int | None, str]:
        log = tmp_path / "log"
        settings: dict[str, object] = {
            "env": {},
            "files": {},
            "out": out,
            "gateway_port": None,
            "timeout_seconds": 60,
            "log": log,
        }
        settings.update(options)
        argv = options.pop("argv", None) or ["sh", "-c", script]
        settings.pop("argv", None)
        status = sandbox.run(argv, tree, **settings)  # type: ignore[arg-type]
        return status, log.read_text()

    return go


def snapshot(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[relative] = f"link {os.readlink(path)}"
        elif path.is_file():
            found[relative] = f"{stat.S_IMODE(path.stat().st_mode):o} {path.read_text()}"
        else:
            found[relative] = "dir"
    return found


def test_the_process_sees_the_files_and_no_repository(run: Run, tree: Path) -> None:
    status, log = run("ls -A; cat src/api.txt; pwd; test ! -e .git && echo no-git")
    assert status == 0
    assert log.split() == [
        "README.md",
        "link",
        "run.sh",
        "src",
        "nothing",
        "yet",
        "/work",
        "no-git",
    ]
    assert (tree / ".git").read_text() == "gitdir: /elsewhere\n"


def test_edits_new_files_and_deletions_come_back(run: Run, tree: Path) -> None:
    script = (
        "echo changed > src/api.txt; mkdir -p deep/er; echo new > deep/er/n.txt;"
        " echo tool > tool.sh; chmod 700 tool.sh; rm README.md; chmod 600 run.sh;"
        " mkdir empty"
    )
    status, _ = run(script)
    assert status == 0
    assert (tree / "src/api.txt").read_text() == "changed\n"
    assert (tree / "deep/er/n.txt").read_text() == "new\n"
    assert not (tree / "README.md").exists()
    assert stat.S_IMODE((tree / "deep/er/n.txt").stat().st_mode) == 0o644
    assert stat.S_IMODE((tree / "tool.sh").stat().st_mode) == 0o755
    assert stat.S_IMODE((tree / "run.sh").stat().st_mode) == 0o644
    assert (tree / "empty").is_dir()
    assert (tree / ".git").is_file()


def test_a_file_replaced_by_a_directory_and_back(run: Run, tree: Path) -> None:
    run("rm README.md; mkdir README.md; echo x > README.md/a; rm -r src; echo f > src")
    assert (tree / "README.md/a").read_text() == "x\n"
    assert (tree / "src").read_text() == "f\n"


@pytest.mark.parametrize(
    "script",
    [
        "ln -s /etc/passwd leak",
        "rm -r src; ln -s /etc src",
        "rm README.md; ln -s src/api.txt README.md",
        "rm link; ln -s /etc/passwd link",
        "rm link; echo plain > link",
        "mkfifo pipe",
        "mkdir .git",
        "mkdir src/.git",
        "echo x > .git",
        "ln README.md hard",
    ],
)
def test_what_a_tree_may_not_hold_is_refused(run: Run, tree: Path, script: str) -> None:
    before = snapshot(tree)
    with pytest.raises(RefusedError):
        run(f"echo edited > src/api.txt; {script}")
    assert snapshot(tree) == before


def test_an_unchanged_symlink_survives(run: Run, tree: Path) -> None:
    status, _ = run("echo edited > README.md; test -L link")
    assert status == 0
    assert os.readlink(tree / "link") == "src/api.txt"
    assert (tree / "README.md").read_text() == "edited\n"


def test_a_deleted_symlink_stays_deleted(run: Run, tree: Path) -> None:
    run("rm link")
    assert not (tree / "link").is_symlink()


def test_the_environment_is_exact(run: Run, monkeypatch: pytest.MonkeyPatch, tree: Path) -> None:
    monkeypatch.setenv("HOST_ONLY_SECRET", "leak")
    monkeypatch.setenv("LANG", "host")
    status, log = run("", argv=["env"], env={"TOKEN": "a=b c", "EMPTY": ""})
    assert status == 0
    seen = dict(line.split("=", 1) for line in log.splitlines())
    assert seen == {
        "HOME": "/home/sandbox",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "RELAY_IN": "/relay/in",
        "RELAY_OUT": "/relay/out",
        "TOKEN": "a=b c",
        "EMPTY": "",
    }


@pytest.mark.parametrize("name", ["HOME", "PATH", "RELAY_IN", "RELAY_OUT", "RELAY_GATEWAY_URL"])
def test_the_variables_the_sandbox_sets_cannot_be_given(run: Run, name: str) -> None:
    with pytest.raises(ValueError, match=name):
        run("true", env={name: "x"})


def test_files_are_read_only_and_out_comes_back(run: Run, tmp_path: Path, out: Path) -> None:
    secret = tmp_path / "brief.md"
    secret.write_text("the brief\n")
    script = (
        "cat /relay/in/brief.md; echo $RELAY_IN;"
        " if 2>/dev/null echo x > /relay/in/brief.md; then echo writable; else echo readonly; fi;"
        " echo result > /relay/out/result.json; mkdir /relay/out/d; echo y > /relay/out/d/e"
    )
    status, log = run(script, files={"brief.md": secret})
    assert status == 0
    assert log.split() == ["the", "brief", "/relay/in", "readonly"]
    assert secret.read_text() == "the brief\n"
    assert (out / "result.json").read_text() == "result\n"
    assert (out / "d/e").read_text() == "y\n"


def test_out_with_a_symlink_is_refused(run: Run) -> None:
    with pytest.raises(RefusedError):
        run("ln -s /etc/passwd /relay/out/leak")


def test_the_home_directory_and_host_files_are_not_visible(
    run: Run, tree: Path, tmp_path: Path
) -> None:
    host_home = str(Path.home())
    script = (
        f"test ! -e {host_home}; test ! -e {tmp_path}; ls /home; ls -A /home/sandbox | wc -l;"
        " echo ok > /home/sandbox/x && echo ok > /tmp/x;"
        " if touch /usr/x 2>/dev/null; then echo rw-root; else echo ro-root; fi;"
        " test ! -e /var/run/docker.sock"
    )
    status, log = run(script)
    assert status == 0, log
    assert log.split() == ["sandbox", "0", "ro-root"]


def test_it_runs_as_a_user_that_is_not_root(run: Run) -> None:
    status, log = run("id -u; id -g; cat /proc/self/status | grep -E '^(CapEff|NoNewPrivs)'")
    assert status == 0
    uid, gid, caps, flag = log.split("\n")[:4]
    assert int(uid) != 0
    assert (int(uid), int(gid)) == (os.getuid(), os.getgid())
    assert caps.split()[1] == "0000000000000000"
    assert flag.split()[1] == "1"


def test_it_has_no_network_without_a_gateway(run: Run) -> None:
    probe = (
        "import socket\n"
        "for target in [('1.1.1.1', 443), ('host.docker.internal', 80), ('example.com', 80)]:\n"
        "    try:\n"
        "        socket.create_connection(target, 3).close()\n"
        "        print('open', target)\n"
        "    except OSError:\n"
        "        print('closed', target)\n"
    )
    status, log = run("", argv=["python", "-c", probe])
    assert status == 0
    assert "open" not in log
    assert log.count("closed") == 3


def test_the_exit_status_comes_back(run: Run) -> None:
    assert run("exit 7")[0] == 7


def test_a_missing_program_exits_127(run: Run) -> None:
    status, log = run("", argv=["no-such-program"])
    assert status == 127
    assert "no-such-program" in log


def test_an_unknown_image_raises(tree: Path, out: Path, tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        DockerSandbox("relay-missing:0").run(
            ["true"],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=10,
            log=tmp_path / "log",
        )


def test_a_timeout_kills_what_called_setsid(run: Run) -> None:
    script = "setsid sh -c 'while :; do sleep 1; done' & while :; do sleep 1; done"
    started = time.monotonic()
    status, _ = run(script, timeout_seconds=3)
    assert status is None
    assert time.monotonic() - started < 30
    assert leftovers() == []


class Serve(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = self.server.body  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def listeners() -> Iterator[tuple[int, int]]:
    servers = []
    for body in (b"gateway-ok", b"other-port"):
        server = HTTPServer((bind_address(), 0), Serve)
        server.body = body  # type: ignore[attr-defined]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    yield servers[0].server_port, servers[1].server_port
    for server in servers:
        server.shutdown()
        server.server_close()


PROBE = """
import json, os, socket, urllib.request
own = socket.gethostbyname(socket.gethostname())
bridge = own.rsplit('.', 1)[0] + '.1'
gateway, other = int(os.environ['GATEWAY']), int(os.environ['OTHER'])
url = os.environ['RELAY_GATEWAY_URL']
result = {'url': url, 'body': urllib.request.urlopen(url, timeout=5).read().decode()}
targets = {
    'host-name-other': ('host.docker.internal', other),
    'host-name-gateway': ('host.docker.internal', gateway),
    'forwarder-other': (url.split('//')[1].split(':')[0], other),
    'bridge-other': (bridge, other),
    'bridge-gateway': (bridge, gateway),
    'internet-ip': ('1.1.1.1', 443),
    'internet-name': ('example.com', 80),
}
for label, target in targets.items():
    try:
        socket.create_connection(target, 3).close()
        result[label] = 'open'
    except OSError:
        result[label] = 'closed'
print(json.dumps(result))
"""


def test_the_gateway_port_answers_and_nothing_else_does(
    run: Run, listeners: tuple[int, int]
) -> None:
    gateway, other = listeners
    status, log = run(
        "",
        argv=["python", "-c", PROBE],
        gateway_port=gateway,
        env={"GATEWAY": str(gateway), "OTHER": str(other)},
    )
    assert status == 0, log
    seen = json.loads(log.splitlines()[-1])
    assert seen["body"] == "gateway-ok"
    assert seen["url"].startswith("http://")
    closed = {label: state for label, state in seen.items() if label not in ("url", "body")}
    assert closed == {
        "host-name-other": "closed",
        "host-name-gateway": "closed",
        "forwarder-other": "closed",
        "bridge-other": "closed",
        "bridge-gateway": "closed",
        "internet-ip": "closed",
        "internet-name": "closed",
    }


def test_interrupting_the_controller_removes_everything(
    docker_image: str, tree: Path, out: Path, tmp_path: Path, listeners: tuple[int, int]
) -> None:
    script = (
        "import sys\nfrom pathlib import Path\n"
        "from relay_controller.container import DockerSandbox\n"
        "DockerSandbox(sys.argv[1]).run(['sleep', '300'], Path(sys.argv[2]), env={}, files={},"
        " out=Path(sys.argv[3]), gateway_port=int(sys.argv[4]), timeout_seconds=300,"
        " log=Path(sys.argv[5]))\n"
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            docker_image,
            str(tree),
            str(out),
            str(listeners[0]),
            str(tmp_path / "log"),
        ],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            names = docker("ps", "--format", "{{.Names}}", "--filter", "label=relay.sandbox=1")
            if "relay-run-" in names:
                break
            time.sleep(0.2)
        else:
            pytest.fail("the sandbox never started")
        os.killpg(child.pid, signal.SIGINT)
        child.wait(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
    assert leftovers() == []
