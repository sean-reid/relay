"""The variables an environment declares, from the table to the arguments of each container."""

from pathlib import Path
from typing import Any

import pytest
from check_support import sh

from relay_controller import container
from relay_controller.container import DockerSandbox, _environment, check_variables
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import ENVIRONMENTS, Environment, Sandboxes, declare

DECLARED = {"GOFLAGS": "-mod=mod", "CARGO_HOME": "/tmp/cargo"}


def spec(env: dict[str, Any]) -> Environment:
    shell = ENVIRONMENTS["shell@project"]
    return Environment(shell.image_dir, "relay-test", "1g", "64m", "64m", env=env)


def test_only_the_go_rust_node_ops_and_tofu_environments_declare_variables() -> None:
    assert [name for name, item in ENVIRONMENTS.items() if item.env] == [
        "go@1.27",
        "rust@1.100",
        "node@26",
        "node@26-browser",
        "ops@1",
        "tofu@1",
    ]


@pytest.mark.parametrize(
    ("variables", "match"),
    [
        ({"1BAD": "x"}, "not an environment variable name"),
        ({"BAD-NAME": "x"}, "not an environment variable name"),
        ({"PATH": "/opt/bin"}, "PATH is set by the sandbox"),
        ({"HOME": "/root"}, "HOME is set by the sandbox"),
        ({"HOSTNAME": "x"}, "HOSTNAME is set by the sandbox"),
        ({"RELAY_IN": "/x"}, "RELAY_IN is set by the sandbox"),
        ({"RELAY_ANYTHING": "x"}, "RELAY_ namespace"),
        ({"A": "one\ntwo"}, "newline or a NUL"),
        ({"A": "one\0two"}, "newline or a NUL"),
        ({"A": "one\r"}, "carriage return"),
        ({"A": "\ud800"}, "cannot be encoded as UTF-8"),
        ({"\ud800": "x"}, "cannot be encoded as UTF-8"),
        ({1: "x"}, "must both be strings"),
        ({"A": 1}, "must both be strings"),
        ({f"V{i}": "x" for i in range(33)}, "32 variables"),
        ({"A": "x" * 4096}, "4096 bytes"),
    ],
)
def test_a_wrong_declaration_is_refused_when_the_environment_is_built(
    variables: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        spec(variables)
    with pytest.raises(ValueError, match=match):
        DockerSandbox("image", variables=variables)


@pytest.mark.parametrize(
    "name",
    [
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "ld_preload",
        "HTTP_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "NO_PROXY",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "BASH_ENV",
        "ENV",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
    ],
)
def test_a_name_that_changes_what_the_checks_load_or_reach_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="so it is refused"):
        check_variables({name: "x"})


@pytest.mark.parametrize("name", ["GOFLAGS", "CARGO_HOME", "ENVIRONMENT", "LDFLAGS", "PROXYCHAINS"])
def test_a_name_that_only_looks_like_a_dangerous_one_is_allowed(name: str) -> None:
    check_variables({name: "x"})


def test_a_refusal_in_the_table_names_the_environment() -> None:
    image = ENVIRONMENTS["shell@project"].image_dir
    with pytest.raises(ValueError, match=r"the environment go@1\.22 is wrong: PATH is set"):
        declare("go@1.22", image, "i", "1g", "1m", "1m", env={"PATH": "x"})


def test_the_declared_mapping_cannot_change_after_validation() -> None:
    source = {"GOFLAGS": "-mod=mod"}
    built = spec(source)
    source["PATH"] = "/evil"
    assert dict(built.env) == {"GOFLAGS": "-mod=mod"}
    with pytest.raises(TypeError):
        built.env["PATH"] = "/evil"  # type: ignore[index]


def test_the_bounds_are_inclusive() -> None:
    check_variables({f"V{i:02}": "x" * 125 for i in range(32)})
    check_variables({"A": "x" * 4095})
    with pytest.raises(ValueError, match="4096 bytes"):
        check_variables({"A": "x" * 4096})


def test_the_sandbox_variables_win_and_the_call_beats_the_environment() -> None:
    declared = {"GOFLAGS": "-mod=mod", "LANG": "declared"}
    found = _environment({"LANG": "call"}, {"RELAY_IN": "/relay/in"}, declared)
    assert found == {
        "HOME": container.HOME,
        "PATH": container.PATH,
        "GOFLAGS": "-mod=mod",
        "LANG": "call",
        "RELAY_IN": "/relay/in",
    }


class Docker:
    """Stands in for docker and records the variables each created container is given."""

    def __init__(self) -> None:
        self.created: list[dict[str, str]] = []

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "create":
            file = Path(args[args.index("--env-file") + 1])
            pairs = (line.partition("=") for line in file.read_text().splitlines())
            self.created.append({k: v for k, _, v in pairs})
        return '["PATH=/usr/bin"]'


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    fake = Docker()

    def start(name: str, timeout_seconds: float, log: Path, max_log_bytes: int) -> Finished:
        log.write_bytes(b"")
        return Finished(0)

    monkeypatch.setattr(container, "docker", fake)
    monkeypatch.setattr(container, "start", start)
    monkeypatch.setitem(ENVIRONMENTS, "test@variables", spec(DECLARED))
    return fake


def boxes() -> Sandboxes:
    return Sandboxes(build=lambda dockerfile, name, seconds, args: f"{name}:test")


def test_every_start_in_an_environment_carries_its_variables(
    docker: Docker, tmp_path: Path
) -> None:
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    sandboxes = boxes()
    box = sandboxes.get("test@variables")
    box.run(
        ["true"],
        tree,
        env={"LANG": "C"},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=5,
        log=tmp_path / "agent.log",
    )
    assert box.runnable("true", tree)
    box.run_in_place(["true"], tree, env={}, timeout_seconds=5, log=tmp_path / "place.log")
    executed = ContainerRunner(sandboxes).execute(
        sh("true", environment="test@variables"), tree, tmp_path / "check.log"
    )
    assert executed.fault is None
    assert len(docker.created) == 5
    for found in docker.created:
        assert {k: found.get(k) for k in DECLARED} == DECLARED
        assert found["PATH"] == container.PATH
        assert found["HOME"] == container.HOME


def test_an_environment_that_declares_nothing_adds_nothing(docker: Docker, tmp_path: Path) -> None:
    box = boxes().get("shell@project")
    box.run_in_place(["true"], tmp_path, env={}, timeout_seconds=5, log=tmp_path / "log")
    assert set(docker.created[0]) == {"HOME", "PATH"}
