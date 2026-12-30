"""relay-worker images build: the names it takes, and room made first on a worker host only."""

import json
import os
from pathlib import Path

import pytest

from relay_controller import dockerio, environments
from relay_controller.dockerio import SandboxError, image_tag
from relay_controller.environments import ENVIRONMENTS, Environment
from relay_worker import images_hygiene, images_main, images_space
from relay_worker.main import main

NAME = "relay-room-test"
LOW = 12.0
ENOUGH = 45.0


def make_tree(base: Path, text: str, *, host: bool) -> Path:
    tree = base / "releases" / text if host else base / text
    (tree / "images" / "room").mkdir(parents=True)
    (tree / "images" / "room" / "Dockerfile").write_text(f"FROM scratch\nLABEL v={text}\n")
    if host:
        (tree / images_space.TREE_MARKER).write_text(f"{text}\n")
    return tree


class Docker:
    """The docker command line: which tags exist, what a prune frees, what a build needs."""

    def __init__(self, disk: "Disk") -> None:
        self.disk = disk
        self.tags: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.prune_fails = False
        self.build_error = ""
        self.used: set[str] = set()

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        self.calls.append(args)
        if args[:3] == ("info", "--format", "{{.DockerRootDir}}"):
            return "/var/lib/docker\n"
        if args[:2] == ("image", "inspect"):
            return "sha256:1\n" if args[-1] in self.tags.values() else ""
        if args[:2] == ("builder", "prune"):
            if self.prune_fails:
                raise SandboxError("docker builder prune failed: daemon busy")
            self.disk.free = ENOUGH
            return ""
        if args[0] == "build":
            if self.build_error:
                raise SandboxError(f"docker build failed: {self.build_error}")
            tag = args[args.index("--tag") + 1]
            self.tags[tag] = tag
            return ""
        if args[:2] == ("image", "ls"):
            return "".join(
                json.dumps(
                    {
                        "Repository": ref.split(":")[0],
                        "Tag": ref.split(":")[1],
                        "ID": ref,
                        "Size": "20GB",
                    }
                )
                + "\n"
                for ref in self.tags
            )
        if args[0] == "ps":
            return "c1\n" if self.used else ""
        if args[0] == "inspect":
            return "\n".join(self.used) + "\n"
        if args[:2] == ("image", "rm"):
            self.tags.pop(args[2], None)
            return ""
        return ""

    def prunes(self) -> int:
        return sum(1 for call in self.calls if call[:2] == ("builder", "prune"))

    def removed(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[:2] == ("image", "rm")]


class Disk:
    def __init__(self, free: float) -> None:
        self.free = free


def setup(
    monkeypatch: pytest.MonkeyPatch, tree: Path, free: float, *, running: bool = False
) -> tuple[Docker, Disk]:
    disk = Disk(free)
    docker = Docker(disk)
    spec = Environment(tree / "images" / "room", NAME, "1g", "1m", "1m")
    for module in (images_main, images_hygiene, images_space, environments):
        monkeypatch.setattr(module, "ENVIRONMENTS", {"room@1": spec})
    monkeypatch.setattr(dockerio, "docker", docker)
    monkeypatch.setattr(dockerio, "IMAGES", tree / "images")
    monkeypatch.setattr(images_main, "available", lambda: True)
    monkeypatch.setattr(images_space, "free_gb", lambda path: disk.free)
    monkeypatch.setattr(images_space, "worker_may_run", lambda: running)
    return docker, disk


def tag_in(tree: Path) -> str:
    return image_tag(tree / "images" / "room" / "Dockerfile", NAME)


def test_a_checkout_never_prunes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tree = make_tree(tmp_path, "checkout", host=False)
    docker, _ = setup(monkeypatch, tree, LOW)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 0
    assert docker.removed() == []


def test_a_release_tree_named_like_a_checkout_without_the_marker_never_prunes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    (tree / images_space.TREE_MARKER).unlink()
    docker, _ = setup(monkeypatch, tree, LOW)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 0


def test_a_worker_tree_with_enough_space_does_not_prune(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, _ = setup(monkeypatch, tree, ENOUGH)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 0
    assert any(call[0] == "build" for call in docker.calls)


def test_too_little_space_prunes_once_before_the_first_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, _ = setup(monkeypatch, tree, LOW)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 1
    kinds = [call[0] for call in docker.calls]
    assert kinds.index("builder") < kinds.index("build")
    prune = next(call for call in docker.calls if call[0] == "builder")
    assert prune == ("builder", "prune", "--force", "--all")
    out = capsys.readouterr().out.splitlines()
    assert sum("free space" in line for line in out) == 1
    assert "12.0 GB before pruning, 45.0 GB after" in " ".join(out)


def test_nothing_to_build_means_no_prune(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, _ = setup(monkeypatch, tree, LOW)
    docker.tags[tag_in(tree)] = tag_in(tree)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 0
    assert not any(call[0] == "build" for call in docker.calls)


def test_a_running_worker_is_not_disturbed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, _ = setup(monkeypatch, tree, LOW, running=True)
    assert main(["images", "build"]) == 0
    assert docker.prunes() == 0


def test_a_failed_prune_is_logged_and_the_build_goes_ahead(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, _ = setup(monkeypatch, tree, LOW)
    docker.prune_fails = True
    assert main(["images", "build"]) == 0
    captured = capsys.readouterr()
    assert (
        "the build cache was not pruned: docker builder prune failed: daemon busy" in captured.err
    )
    assert any(call[0] == "build" for call in docker.calls)


def test_a_build_that_runs_out_of_space_says_so_with_the_numbers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = make_tree(tmp_path, "abc", host=True)
    docker, disk = setup(monkeypatch, tree, ENOUGH)
    docker.build_error = "failed to solve: no space left on device"
    monkeypatch.setattr(images_space, "free_gb", lambda path: 0.4)
    assert main(["images", "build"]) == 1
    err = capsys.readouterr().err.strip()
    assert err == (
        f"{tag_in(tree)} failed: docker build failed: failed to solve: no space left on device "
        "(0.4 GB is free on /var/lib/docker, and a build can need 30 GB)"
    )
    assert disk.free == ENOUGH


@pytest.mark.parametrize(
    ("host", "free", "note"),
    [(True, LOW, True), (True, ENOUGH, False), (False, LOW, False)],
)
def test_another_build_error_is_kept_and_the_free_space_is_added_only_on_a_host_that_is_low(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    host: bool,
    free: float,
    note: bool,
) -> None:
    tree = make_tree(tmp_path, "abc", host=host)
    docker, _ = setup(monkeypatch, tree, free)
    docker.build_error = "could not resolve host"
    monkeypatch.setattr(images_space, "free_gb", lambda path: free)
    assert main(["images", "build"]) == 1
    err = capsys.readouterr().err
    assert "failed: docker build failed: could not resolve host" in err
    assert ("12.0 GB is free on /var/lib/docker" in err) is note


def test_a_superseded_image_that_a_container_uses_stays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    new = make_tree(tmp_path, "new", host=True)
    older = make_tree(tmp_path, "older", host=True)
    docker, _ = setup(monkeypatch, new, LOW)
    docker.tags[tag_in(older)] = tag_in(older)
    docker.used = {tag_in(older)}
    monkeypatch.setattr(images_space, "free_gb", lambda path: LOW)
    assert main(["images", "build"]) == 0
    assert docker.removed() == []


def test_images_of_neither_this_release_nor_the_current_one_go_and_the_current_ones_stay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live = make_tree(tmp_path, "live", host=True)
    new = make_tree(tmp_path, "new", host=True)
    older = make_tree(tmp_path, "older", host=True)
    (tmp_path / "current").symlink_to(live)
    docker, _ = setup(monkeypatch, new, LOW)
    for tree in (live, older):
        docker.tags[tag_in(tree)] = tag_in(tree)
    monkeypatch.setattr(images_space, "free_gb", lambda path: LOW)
    assert main(["images", "build"]) == 0
    assert [call[2] for call in docker.removed()] == [tag_in(older)]
    assert tag_in(live) in docker.tags
    assert tag_in(new) in docker.tags


def test_no_image_goes_when_the_current_release_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live = make_tree(tmp_path, "live", host=True)
    new = make_tree(tmp_path, "new", host=True)
    (tmp_path / "current").symlink_to(live)
    docker, _ = setup(monkeypatch, new, LOW)
    docker.tags[tag_in(live)] = tag_in(live)
    (live / "images" / "room" / "Dockerfile").unlink()
    monkeypatch.setattr(images_space, "free_gb", lambda path: LOW)
    assert main(["images", "build"]) == 0
    assert docker.removed() == []


def test_the_worker_unit_state_comes_from_systemctl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    states = {"active": 0, "inactive": 3, "activating": 0}
    for state, code in states.items():
        script = bin_dir / "systemctl"
        script.write_text(f"#!/bin/sh\necho {state}\nexit {code}\n")
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        assert images_space.worker_may_run() is (state != "inactive")
    script.unlink()
    monkeypatch.setenv("PATH", str(bin_dir))
    assert images_space.worker_may_run() is True


def test_a_live_release_without_the_args_directory_keeps_every_image_of_that_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live = make_tree(tmp_path, "live", host=True)
    new = make_tree(tmp_path, "new", host=True)
    older = make_tree(tmp_path, "older", host=True)
    (tmp_path / "current").symlink_to(live)
    (new / "images" / "room-core").mkdir()
    (new / "images" / "room-core" / "build-args").write_text("VERSION=2\n")
    docker, _ = setup(monkeypatch, new, LOW)
    room = Environment(new / "images" / "room", NAME, "1g", "1m", "1m")
    core = Environment(
        new / "images" / "room",
        "relay-room-core",
        "1g",
        "1m",
        "1m",
        args_dir=new / "images" / "room-core",
    )
    for module in (images_main, images_hygiene, images_space, environments):
        monkeypatch.setattr(module, "ENVIRONMENTS", {"room@1": room, "room-core@1": core})
    kept = f"relay-room-core:{'a' * 16}"
    docker.tags[kept] = kept
    docker.tags[tag_in(older)] = tag_in(older)
    monkeypatch.setattr(images_space, "free_gb", lambda path: LOW)
    assert main(["images", "build"]) == 0
    assert [call[2] for call in docker.removed()] == [tag_in(older)]
    assert kept in docker.tags


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> Docker:
    found = Docker(Disk(ENOUGH))
    monkeypatch.setattr(dockerio, "docker", found)
    monkeypatch.setattr(images_main, "available", lambda: True)
    return found


def repositories(docker: Docker) -> list[str]:
    return sorted({tag.split(":")[0] for tag in docker.tags})


def built(capsys: pytest.CaptureFixture[str]) -> list[str]:
    lines = capsys.readouterr().out.splitlines()
    return [line.split(":")[0] for line in lines if " built in " in line]


@pytest.mark.parametrize("given", ["python", "shell@project"])
def test_a_name_builds_only_that_image(
    named: Docker, capsys: pytest.CaptureFixture[str], given: str
) -> None:
    assert main(["images", "build", given]) == 0
    assert repositories(named) == ["relay-python"]
    assert built(capsys) == ["relay-python"]


def test_two_names_build_both_and_no_name_builds_all(
    named: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["images", "build", "go", "python"]) == 0
    assert built(capsys) == ["relay-go", "relay-python"]
    assert main(["images", "build"]) == 0
    assert len(repositories(named)) == len(ENVIRONMENTS)


def test_an_image_on_top_of_another_builds_its_base_too(named: Docker) -> None:
    assert main(["images", "build", "node-browser"]) == 0
    assert repositories(named) == ["relay-node", "relay-node-browser"]


def test_an_unknown_name_lists_the_names_and_builds_nothing(
    named: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["images", "build", "python", "cobol"]) == 2
    assert capsys.readouterr().err == (
        "there is no environment named cobol; the names are generic, go, lean, lean-core, "
        "node, node-browser, ops, python, rust, tofu\n"
    )
    assert named.calls == []
