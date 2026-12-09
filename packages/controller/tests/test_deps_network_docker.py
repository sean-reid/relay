"""What the fetch container can reach, and what a bad lock does, proven in real containers."""

import socket
import textwrap
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from deps_box import ENV, Box, box, indexed, project, simple
from deps_support import sha, wheel
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller import deps_build
from relay_controller.container import DockerSandbox
from relay_controller.deps_proxy import Egress, Running, serve
from relay_controller.deps_types import DependencyError, DependencyOutageError
from relay_controller.sandbox_net import Gateway, bind_address

pytestmark = pytest.mark.docker

DIRECT = textwrap.dedent(
    """
    import socket, sys
    for target in sys.argv[1:]:
        host, port = target.rsplit(":", 1)
        try:
            socket.create_connection((host, int(port)), timeout=4).close()
            print("OPEN", target)
        except OSError as error:
            print("closed", target, type(error).__name__)
    try:
        print("RESOLVED", socket.gethostbyname("example.com"))
    except OSError:
        print("no-dns")
    """
)
TUNNEL = textwrap.dedent(
    """
    import os, socket, sys
    proxy = os.environ["HTTPS_PROXY"].removeprefix("http://")
    host, port = proxy.rsplit(":", 1)
    for target in sys.argv[1:]:
        peer = socket.create_connection((host, int(port)), timeout=10)
        peer.sendall(f"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n".encode())
        peer.settimeout(10)
        answer = peer.recv(200).split(b"\\r\\n")[0].decode()
        print(target, "->", answer)
        peer.close()
    """
)


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


@contextmanager
def fetch_network(ready: Box, egress: Egress) -> Iterator[tuple[Running, Gateway]]:
    sandbox = ready.sandboxes.get(ENV)
    with serve(egress, bind_address()) as running, sandbox.network(running.port) as net:
        assert net is not None
        yield running, net


def probe(ready: Box, net: Gateway, code: str, *args: str) -> str:
    sandbox: DockerSandbox = ready.sandboxes.get(ENV)
    log = ready.root / "probe.log"
    finished = sandbox.run_step(
        ["python", "-c", code, *args], [], {"HTTPS_PROXY": net.url}, net.network, 120, log
    )
    assert finished.status == 0, log.read_text()
    return log.read_text()


@pytest.fixture
def ready(docker_image: str, tmp_path: Path) -> Iterator[Box]:
    with box(docker_image, tmp_path, {}) as found:
        yield found


def host_listener() -> tuple[socket.socket, list[str], int]:
    """A server on every interface of this machine, which must never be reached."""
    server = socket.socket()
    server.bind(("0.0.0.0", 0))
    server.listen(8)
    hits: list[str] = []

    def accept() -> None:
        while True:
            try:
                _, peer = server.accept()
            except OSError:
                return
            hits.append(peer[0])

    threading.Thread(target=accept, daemon=True).start()
    return server, hits, server.getsockname()[1]


def test_the_fetch_container_has_no_route_but_the_proxy(ready: Box) -> None:
    server, hits, port = host_listener()
    try:
        with fetch_network(ready, Egress(("pypi.org", "files.pythonhosted.org"))) as (_, net):
            log = probe(
                ready,
                net,
                DIRECT,
                "1.1.1.1:443",
                "8.8.8.8:53",
                "169.254.169.254:80",
                "pypi.org:443",
                f"host.docker.internal:{port}",
                f"172.17.0.1:{port}",
                f"192.168.65.254:{port}",
                f"192.168.65.2:{port}",
                f"relay-gateway:{port}",
                f"127.0.0.1:{port}",
            )
    finally:
        server.close()
    assert "OPEN" not in log, log
    assert "RESOLVED" not in log, log
    assert hits == []


@pytest.mark.parametrize(
    "target",
    [
        "example.com:443",
        "pypi.org:80",
        "pypi.org:22",
        "pypi.org:8443",
        "1.1.1.1:443",
        "[::1]:443",
        "127.0.0.1:443",
        "169.254.169.254:80",
        "169.254.169.254:443",
        "10.0.0.1:443",
        "pypi.org.evil.example:443",
        "evilpypi.org:443",
    ],
)
def test_the_proxy_refuses_other_hosts_ports_and_addresses(ready: Box, target: str) -> None:
    with fetch_network(ready, Egress(("pypi.org", "files.pythonhosted.org"))) as (running, net):
        log = probe(ready, net, TUNNEL, target)
    assert "-> HTTP/1.1 200" not in log, log
    assert running.tally.tunnelled == []


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "fd00::1",
    ],
)
def test_a_name_that_resolves_to_a_private_or_metadata_address_gets_no_tunnel(
    ready: Box, address: str
) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return [address]

    with fetch_network(ready, Egress(("pypi.org",), resolve=resolve)) as (running, net):
        log = probe(ready, net, TUNNEL, "pypi.org:443")
    assert "-> HTTP/1.1 502" in log, log
    assert running.tally.tunnelled == []


def refused(ready: Box, files: dict[str, bytes]) -> DependencyError:
    with pytest.raises(DependencyError) as caught, ready.prepare(files):
        pass
    return caught.value


def test_a_download_that_does_not_match_the_lock_names_the_package(
    docker_image: str, tmp_path: Path
) -> None:
    good = wheel("relaytest_pkg")
    served = (good[0], wheel("relaytest_pkg", files={"extra.py": "x = 1\n"})[1])
    with box(docker_image, tmp_path, indexed(served)) as ready:
        error = refused(ready, project(**{"relaytest-pkg": good}))
    assert "does not match the hash in the lock" in str(error)
    assert "relaytest-pkg==1.0" in str(error)


def test_a_package_with_only_a_source_distribution_in_the_lock_is_named(
    docker_image: str, tmp_path: Path
) -> None:
    with box(docker_image, tmp_path, {}) as ready:
        error = refused(ready, project(**{"relaytest-pkg": ("", b"source")}))
        assert ready.index.served == []
    assert "relaytest-pkg 1.0 has only a source distribution" in str(error)


def test_a_package_the_index_only_has_as_source_is_named(docker_image: str, tmp_path: Path) -> None:
    source = b"not a wheel"
    wheels = {"relaytest-pkg": {"relaytest_pkg-1.0.tar.gz": source}}
    requirements = f"relaytest-pkg==1.0 --hash=sha256:{sha(source)}\n"
    with box(docker_image, tmp_path, wheels) as ready:
        error = refused(ready, {"requirements.txt": requirements.encode()})
    assert "relaytest-pkg==1.0 has no wheel for linux/" in str(error)
    assert "wheels only" in str(error)


def test_a_wheel_for_another_platform_is_named(docker_image: str, tmp_path: Path) -> None:
    other = wheel("relaytest_pkg", tag="cp39-cp39-win_amd64")
    with box(docker_image, tmp_path, indexed(other)) as ready:
        error = refused(ready, project(**{"relaytest-pkg": other}))
    assert "relaytest-pkg==1.0 has no wheel for linux/" in str(error)


@pytest.mark.parametrize(
    "line",
    [
        "git+https://github.com/example/pkg.git#egg=pkg",
        "pkg @ https://example.com/pkg-1.0-py3-none-any.whl",
        "--extra-index-url https://example.com/simple",
        "--index-url https://example.com/simple",
        "--find-links https://example.com/wheels",
        "-r other.txt",
        "-e .",
        "./pkg",
    ],
)
def test_a_requirements_file_with_a_line_that_changes_the_source_is_not_used_and_never_reaches_the_network(
    docker_image: str, tmp_path: Path, line: str
) -> None:
    good = wheel("relaytest_pkg")
    hashed = f"relaytest-pkg==1.0 --hash=sha256:{sha(good[1])}"
    said: list[str] = []
    with box(docker_image, tmp_path, indexed(good)) as ready:
        ready.deps.say = said.append
        with ready.prepare({"requirements.txt": f"{hashed}\n{line}\n".encode()}) as found:
            assert found == {}
        assert ready.index.served == []
    assert len(said) == 1
    assert "line 2" in said[0]


@pytest.mark.parametrize("source", ["git", "url", "registry"])
def test_a_lock_that_points_at_another_source_is_refused_before_any_fetch(
    docker_image: str, tmp_path: Path, source: str
) -> None:
    built, files = simple()
    text = files["uv.lock"]
    new = {
        "git": b'{ git = "https://github.com/example/relaytest-pkg" }',
        "url": b'{ url = "https://example.com/relaytest.whl" }',
        "registry": b'{ registry = "https://packages.example.com/simple" }',
    }[source]
    files["uv.lock"] = text.replace(b'{ registry = "https://pypi.org/simple" }', new)
    with box(docker_image, tmp_path, indexed(built)) as ready:
        error = refused(ready, files)
        assert ready.index.served == []
    assert "relaytest-pkg comes from" in str(error)


def test_a_download_from_another_host_is_refused_by_the_proxy(
    docker_image: str, tmp_path: Path
) -> None:
    built, files = simple()
    with box(docker_image, tmp_path, indexed(built), link_host="evil.test") as ready:
        error = refused(ready, files)
        assert ready.index.served == ["/simple/relaytest-pkg/"]
    assert "a download was refused: evil.test" in str(error)


def test_a_registry_that_answers_with_errors_is_an_outage_and_leaves_no_entry(
    docker_image: str, tmp_path: Path
) -> None:
    built, files = simple()
    with box(docker_image, tmp_path, indexed(built), broken=True) as ready:
        with pytest.raises(DependencyOutageError), ready.prepare(files):
            pass
        assert not list((tmp_path / "cache" / "entries").iterdir())
        assert not list((tmp_path / "cache" / "tmp").iterdir())


def test_a_name_that_does_not_resolve_is_an_outage(docker_image: str, tmp_path: Path) -> None:
    built, files = simple()

    async def resolve(host: str, port: int) -> list[str]:
        raise socket.gaierror("no such name")

    with box(docker_image, tmp_path, indexed(built)) as ready:
        egress = ready.index.egress()
        ready.deps._egress["python"] = Egress(
            egress.hosts, egress.port, resolve, egress.permit, extra_env=egress.extra_env,
            files=egress.files,
        )  # fmt: skip
        with pytest.raises(DependencyOutageError), ready.prepare(files):
            pass


def test_packages_over_the_size_limit_are_named_by_size(
    docker_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = wheel("relaytest_pkg", files={"blob.bin": "x" * (3 << 20)})
    monkeypatch.setattr(deps_build, "MAX_FETCH_BYTES", 1 << 20)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 3600)
    with box(docker_image, tmp_path, indexed(big)) as ready:
        error = refused(ready, project(**{"relaytest-pkg": big}))
    assert "over the 1 MiB limit" in str(error)
    assert "relaytest_pkg-1.0-py3-none-any.whl" in str(error)


@pytest.mark.parametrize(
    ("status", "error", "says"),
    [
        (3, DependencyError, "go.sum has no entry for example.com/x"),
        (4, DependencyOutageError, "the proxy answered 503"),
    ],
)
def test_a_fetch_program_of_relays_own_says_which_kind_of_failure_it_met(
    docker_image: str, tmp_path: Path, status: int, error: type[Exception], says: str
) -> None:
    from dataclasses import replace

    from deps_support import MapSource

    from relay_controller.deps import Dependencies
    from relay_controller.deps_python import PYTHON
    from relay_controller.deps_types import Step

    line = {3: f"relay-fetch: refused {says}", 4: f"relay-fetch: {says}"}[status]
    program = f"echo '{line}'; exit {status}"
    ecosystem = replace(PYTHON, fetch=lambda resolved: Step(("sh", "-c", program)))
    built, files = simple()
    with box(docker_image, tmp_path, indexed(built)) as ready:
        deps = Dependencies(tmp_path / "other", [ecosystem], {"python": ready.index.egress()})
        with (
            pytest.raises(error, match=says),
            deps.prepare(ready.sandboxes, MapSource(files), [ENV]),
        ):
            pass


def test_a_registry_that_drops_connections_is_an_outage_and_not_a_package_with_no_wheel(
    docker_image: str, tmp_path: Path
) -> None:
    built, files = simple()
    with (
        box(docker_image, tmp_path, indexed(built), drop=1000) as ready,
        pytest.raises(DependencyOutageError) as caught,
        ready.prepare(files),
    ):
        pass
    assert caught.value.network
    assert not list((tmp_path / "cache" / "entries").iterdir())


def test_a_registry_that_drops_a_few_connections_is_retried_by_the_fetch(
    docker_image: str, tmp_path: Path
) -> None:
    built, files = simple()
    with (
        box(docker_image, tmp_path, indexed(built), drop=2) as ready,
        ready.prepare(files) as found,
    ):
        assert found[ENV].count == 1


def test_a_registry_that_answers_a_tls_hello_with_text_is_an_outage_too(
    docker_image: str, tmp_path: Path
) -> None:
    built, files = simple()
    with (
        box(docker_image, tmp_path, indexed(built), drop=1000, garbage=True) as ready,
        pytest.raises(DependencyOutageError) as caught,
        ready.prepare(files),
    ):
        pass
    assert caught.value.network
