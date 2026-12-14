"""What an ecosystem may ask of the shared part, with Python as its only user."""

import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from deps_support import MapSource, sha, wheel

from relay_controller.container import DockerSandbox
from relay_controller.deps import cache_key, read_files, safe_path
from relay_controller.deps_python import PYTHON, parse, verify
from relay_controller.deps_source import CommitSource
from relay_controller.deps_types import Chosen, DependencyError, Installed, Step
from relay_controller.workspace import Workspace


def installed(**fields: object) -> Installed:
    return Installed(replace(PYTHON, **fields), "k" * 64, "d" * 64, 1, Path("/tree"), "i" * 64)  # type: ignore[arg-type]


def test_a_second_round_of_reads_follows_what_the_first_found() -> None:
    source = MapSource({"lock": b"a b", "a/x": b"1", "b/x": b"2", "c/x": b"3"})
    eco = replace(
        PYTHON,
        reads=("lock",),
        more=lambda found, tracked: tuple(f"{p}/x" for p in found["lock"].decode().split()),
    )
    assert read_files(eco, source) == {"lock": b"a b", "a/x": b"1", "b/x": b"2"}


def test_a_second_round_is_bounded_and_names_what_it_asked_for() -> None:
    def asking(count: int) -> Any:
        return replace(
            PYTHON,
            reads=(),
            more=lambda found, tracked: tuple(f"d{i}/package.json" for i in range(count)),
            more_what="workspace package.json files",
        )

    assert read_files(asking(256), MapSource({})) == {}
    with pytest.raises(
        DependencyError, match=r"names 257 workspace package\.json files to read; the limit is 256"
    ):
        read_files(asking(257), MapSource({}))


@pytest.mark.parametrize(
    "path",
    ["../x", "/etc/passwd", "-r", "a//b", "a/../b", ".git/config", "a/.git/x", "", "a\\b", "a\0b"],
)
def test_a_path_outside_the_commit_is_refused(path: str) -> None:
    assert not safe_path(path)
    eco = replace(PYTHON, reads=(), more=lambda found, tracked: (path,))
    with pytest.raises(DependencyError, match="not a path inside"):
        read_files(eco, MapSource({}))


def test_ordinary_paths_are_allowed() -> None:
    assert all(safe_path(p) for p in ("package.json", "packages/a/package.json", ".npm-cache/x"))


def test_the_check_of_what_was_fetched_is_made_here_on_the_host(tmp_path: Path) -> None:
    good, other = wheel("a")[1], wheel("b")[1]
    listed = parse(f"a==1 --hash=sha256:{sha(good)}\n")
    (tmp_path / "a-1-py3-none-any.whl").write_bytes(good)
    assert verify(listed, tmp_path) == 1
    (tmp_path / "b-1-py3-none-any.whl").write_bytes(other)
    with pytest.raises(DependencyError, match=r"b-1-py3-none-any\.whl does not match"):
        verify(listed, tmp_path)


def test_an_ecosystem_can_replace_the_setup_of_the_environment_while_it_is_mounted() -> None:
    base = DockerSandbox("image", setup=("sh", "-c", "env setup"))
    assert base.with_dependencies(installed())._setup == ("sh", "-c", "env setup")
    assert base.with_dependencies(installed(setup=("sh", "-c", "mine")))._setup == (
        "sh",
        "-c",
        "mine",
    )
    assert base.with_dependencies(installed(setup=()))._setup == ()
    assert base._setup == ("sh", "-c", "env setup")


def test_the_source_commit_says_whether_a_directory_is_committed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "vendor" / "x").mkdir(parents=True)
    (repo / "vendor" / "x" / "f.txt").write_text("1")
    (repo / "uv.lock").write_text("lock")
    (repo / "link").symlink_to("uv.lock")
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
    }
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for command in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True, env=env)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    ).stdout.strip()
    bundle = tmp_path / "b.bundle"
    subprocess.run(
        ["git", "-C", str(repo), "bundle", "create", str(bundle), "--all"],
        check=True,
        env=env,
        capture_output=True,
    )
    workspace = Workspace(tmp_path / "work", datetime.now(UTC))
    workspace.import_bundle(bundle, head)
    source = CommitSource(workspace, head)
    assert source.committed("vendor")
    assert source.committed("vendor/x")
    assert source.committed("uv.lock")
    assert not source.committed("node_modules")
    assert source.read("uv.lock") == b"lock"
    assert source.read("missing") is None
    with pytest.raises(DependencyError, match="not a regular file"):
        source.read("link")
    with pytest.raises(DependencyError, match="not a regular file"):
        source.read("vendor")


def test_an_ecosystem_is_given_the_tracked_paths_to_choose_what_it_reads() -> None:
    source = MapSource(
        {
            "Cargo.toml": b"",
            "crates/a/Cargo.toml": b"a",
            "crates/b/Cargo.toml": b"b",
            "x/y.txt": b"",
        }
    )
    eco = replace(
        PYTHON,
        reads=("Cargo.toml",),
        more=lambda found, tracked: tuple(p for p in tracked() if p.startswith("crates/")),
    )
    assert sorted(read_files(eco, source)) == [
        "Cargo.toml",
        "crates/a/Cargo.toml",
        "crates/b/Cargo.toml",
    ]


def test_the_host_check_is_strict_over_the_whole_folder(tmp_path: Path) -> None:
    one = wheel("a")[1]
    listed = parse(f"a==1 --hash=sha256:{sha(one)}\n")
    (tmp_path / "a-1-py3-none-any.whl").write_bytes(one)
    assert verify(listed, tmp_path) == 1
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "b-1-py3-none-any.whl").write_bytes(one)
    with pytest.raises(DependencyError, match="is not a wheel in the download"):
        verify(listed, tmp_path)
    (tmp_path / "nested" / "b-1-py3-none-any.whl").unlink()
    (tmp_path / "nested").rmdir()
    (tmp_path / "link.whl").symlink_to("a-1-py3-none-any.whl")
    with pytest.raises(DependencyError, match="is not a plain file"):
        verify(listed, tmp_path)
    (tmp_path / "link.whl").unlink()
    (tmp_path / "notes.txt").write_bytes(one)
    with pytest.raises(DependencyError, match="is not a wheel in the download"):
        verify(listed, tmp_path)


def test_a_variable_of_an_ecosystem_replaces_the_environments_only_while_mounted() -> None:
    base = DockerSandbox("image", variables={"GOFLAGS": "-mod=vendor", "KEEP": "1"})
    plain = base._env({}, {})
    assert plain["GOFLAGS"] == "-mod=vendor"
    mounted = base.with_dependencies(installed(variables={"GOFLAGS": "-mod=readonly"}))
    found = mounted._env({}, {})
    assert found["GOFLAGS"] == "-mod=readonly"
    assert found["KEEP"] == "1"
    assert base._env({}, {})["GOFLAGS"] == "-mod=vendor"


def key(ecosystem: Any, chosen: Chosen | None = None) -> str:
    return cache_key(
        ecosystem,
        "shell@project",
        "sha256:" + "1" * 64,
        "linux/aarch64",
        {"uv.lock": b"lock"},
        chosen or Chosen("uv", export=Step(("uv", "export"), {"uv.lock": b"lock"}, {"A": "1"})),
    )


def with_files(extra: dict[str, bytes], executable: frozenset[str] = frozenset()) -> Any:
    def make(resolved: Any) -> Step:
        base = PYTHON.fetch(resolved)
        return Step(base.argv, {**base.files, **extra}, base.env, executable)

    return make


@pytest.mark.parametrize(
    "change",
    [
        {"fetch": lambda r: Step(("pip", "download", "--other"))},
        {"install": lambda r: Step(("sh", "-c", "different"))},
        {"fetch": lambda r: Step(PYTHON.fetch(r).argv, env={"X": "1"})},
        {"install": lambda r: Step(PYTHON.install(r).argv, env={"X": "1"})},
        {"fetch": with_files({"unpack.py": b"one"})},
        {"install": with_files({"unpack.py": b"two"})},
        {"fetch": with_files({"unpack.py": b"one"}, frozenset({"unpack.py"}))},
        {"setup": ("sh", "-c", "setup")},
        {"setup": ()},
        {"mount": "/opt/other"},
        {"path_dirs": ("bin", "sbin")},
        {"variables": {"VIRTUAL_ENV": "/opt/other"}},
    ],
    ids=lambda change: next(iter(change)),
)
def test_the_cache_key_covers_how_an_install_is_made(change: dict[str, Any]) -> None:
    assert key(PYTHON) == key(PYTHON)
    assert key(replace(PYTHON, **change)) != key(PYTHON)


def test_the_cache_key_covers_the_unpacker_file_by_content() -> None:
    one = replace(PYTHON, install=with_files({"unpack.py": b"one"}))
    two = replace(PYTHON, install=with_files({"unpack.py": b"two"}))
    assert key(one) != key(two)
    assert key(one) == key(replace(PYTHON, install=with_files({"unpack.py": b"one"})))


def test_the_cache_key_covers_the_command_that_reads_the_lock() -> None:
    other = Chosen(
        "uv", export=Step(("uv", "export", "--all-groups"), {"uv.lock": b"lock"}, {"A": "1"})
    )
    assert key(PYTHON, other) != key(PYTHON)
    env = Chosen("uv", export=Step(("uv", "export"), {"uv.lock": b"lock"}, {"A": "2"}))
    assert key(PYTHON, env) != key(PYTHON)


def test_the_second_round_is_refused_past_32_mib_and_names_the_files() -> None:
    big = b"x" * (8 << 20)
    names = [f"d{i}/package.json" for i in range(6)]
    source = MapSource({"lock": b"l", **dict.fromkeys(names, big)})
    eco = replace(
        PYTHON,
        reads=("lock",),
        more=lambda found, tracked: tuple(names),
        more_what="workspace package.json files",
    )
    with pytest.raises(
        DependencyError,
        match=r"the workspace package\.json files come to 34 MB, over the 32 MiB limit; "
        r"the largest are d\d/package\.json, d\d/package\.json, d\d/package\.json",
    ):
        read_files(eco, source)
    assert len(read_files(eco, MapSource({"lock": b"l", **dict.fromkeys(names[:3], big)}))) == 4


def test_a_step_of_relays_own_is_refused_by_a_sandbox_that_has_an_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import relay_controller.container as container

    monkeypatch.setattr(container, "docker", lambda *a, **k: pytest.fail("docker was asked"))
    mounted = DockerSandbox("image").with_dependencies(installed())
    with pytest.raises(ValueError, match="no install mounted"):
        mounted.run_step(["true"], [], {}, "none", 10, tmp_path / "log")


def test_a_step_of_relays_own_on_a_plain_sandbox_has_no_install_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def create(self: DockerSandbox, name: str, argv: Any, mounts: Any, *rest: Any) -> None:
        seen.append([mount.target for mount in mounts])

    monkeypatch.setattr(DockerSandbox, "_create", create)
    monkeypatch.setattr(DockerSandbox, "_image_variables", lambda self: ())
    import relay_controller.container as container

    monkeypatch.setattr(container, "start", lambda *a, **k: object())
    monkeypatch.setattr(container, "remove", lambda *a, **k: None)
    DockerSandbox("image").run_step(["true"], [], {}, "none", 10, tmp_path / "log")
    assert seen == [[]]
    mounted = DockerSandbox("image").with_dependencies(installed())
    with pytest.raises(AssertionError, match="plain step was given an install"):
        mounted._launch(["true"], [], {}, "none", 10, tmp_path / "log", None, plain=True)
