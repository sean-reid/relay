"""relay-worker images list and images prune: which images go, and what is printed."""

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError
from relay_controller.environments import ENVIRONMENTS
from relay_worker.images_hygiene import Image, select
from relay_worker.main import main

CURRENT = {"relay-a": {"relay-a:new"}, "relay-b": None}


def image(repository: str, tag: str, ident: str = "x") -> Image:
    return Image(repository, tag, f"sha256:{ident}", "1GB")


def test_the_current_tag_stays_and_an_older_tag_of_the_same_name_goes() -> None:
    old, new = image("relay-a", "old", "1"), image("relay-a", "new", "2")
    assert select([old, new], CURRENT, set()) == ([old], [], ["relay-b"])


def test_an_image_of_another_repository_is_never_selected() -> None:
    other = image("relay-probe", "latest")
    assert select([other], CURRENT, set()) == ([], [], ["relay-b"])


def test_an_image_a_container_uses_is_skipped_and_reported() -> None:
    old = image("relay-a", "old", "1")
    assert select([old], CURRENT, {"sha256:1"}) == ([], [old], ["relay-b"])


def test_a_name_whose_tag_cannot_be_computed_loses_nothing() -> None:
    old = image("relay-b", "old")
    assert select([old], CURRENT, set()) == ([], [], ["relay-b"])


class Docker:
    """A daemon that answers image ls, ps, inspect, system df and image rm as Docker prints them."""

    def __init__(self, images: list[tuple[str, str, str]], used: set[str] | None = None) -> None:
        self.images = images
        self.used = used or set()
        self.removed: list[str] = []
        self.refuse: set[str] = set()
        self.down = False

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        if self.down:
            raise SandboxError(f"docker {args[0]} failed: the daemon is not running")
        if args[:2] == ("image", "ls"):
            return "".join(
                json.dumps({"Repository": r, "Tag": t, "ID": f"sha256:{i}", "Size": "2GB"}) + "\n"
                for r, t, i in self.images
            )
        if args[0] == "ps":
            return "c1\n" if self.used else ""
        if args[0] == "inspect":
            return "".join(f"sha256:{i}\n" for i in sorted(self.used))
        if args[:2] == ("image", "rm"):
            if args[2] in self.refuse:
                raise SandboxError("docker image rm failed: conflict")
            self.removed.append(args[2])
            return ""
        if args[:2] == ("system", "df"):
            return json.dumps({"Type": "Build Cache", "Size": "70GB", "Reclaimable": "14GB"}) + "\n"
        return ""


@pytest.fixture
def current() -> dict[str, str]:
    return {spec.image_name: spec.tag for spec in ENVIRONMENTS.values()}


def install(monkeypatch: pytest.MonkeyPatch, fake: Docker) -> Docker:
    monkeypatch.setattr(dockerio, "docker", fake)
    return fake


def test_prune_removes_only_superseded_sandbox_images(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name, tag = next(iter(current.items()))
    fake = install(
        monkeypatch,
        Docker(
            [
                (name, tag.split(":")[1], "1"),
                (name, "0123456789abcdef", "2"),
                ("relay-probe", "latest", "3"),
                ("ubuntu", "24.04", "4"),
            ]
        ),
    )
    assert main(["images", "prune"]) == 0
    assert fake.removed == [f"{name}:0123456789abcdef"]
    assert capsys.readouterr().out == f"removed {name}:0123456789abcdef 2GB\n"


def test_prune_skips_an_image_in_use_and_says_so(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name = next(iter(current))
    fake = install(monkeypatch, Docker([(name, "0123456789abcdef", "2")], used={"2"}))
    assert main(["images", "prune"]) == 0
    assert fake.removed == []
    assert capsys.readouterr().out == f"{name}:0123456789abcdef in use, skipped\n"


def test_prune_removes_nothing_for_a_name_whose_tag_fails(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    failing, other = list(current)[:2]
    real = dockerio.image_tag

    def broken(dockerfile: Path, name: str, args: Mapping[str, str] | None = None) -> str:
        if name == failing:
            raise OSError("the Dockerfile is gone")
        return real(dockerfile, name, args)

    monkeypatch.setattr("relay_worker.images_hygiene.image_tag", broken)
    fake = install(monkeypatch, Docker([(failing, "aaaa", "1"), (other, "bbbb", "2")]))
    assert main(["images", "prune"]) == 1
    assert fake.removed == [f"{other}:bbbb"]
    assert f"{failing} kept" in capsys.readouterr().err


def test_a_refused_removal_is_reported_and_the_rest_still_go(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name = next(iter(current))
    fake = install(monkeypatch, Docker([(name, "aaaa", "1"), (name, "bbbb", "2")]))
    fake.refuse = {f"{name}:aaaa"}
    assert main(["images", "prune"]) == 1
    assert fake.removed == [f"{name}:bbbb"]
    assert f"{name}:aaaa not removed" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["prune", "list"])
def test_an_unreachable_daemon_exits_one_and_removes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    fake = install(monkeypatch, Docker([]))
    fake.down = True
    assert main(["images", action]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Docker is not answering" in captured.err


def test_list_marks_the_current_tag_and_prints_the_build_cache(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name, tag = next(iter(current.items()))
    fake = install(monkeypatch, Docker([(name, tag.split(":")[1], "1"), (name, "old0", "2")]))
    assert main(["images", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"{name} {tag.split(':')[1]} current 2GB" in lines
    assert f"{name} old0 superseded 2GB" in lines
    assert lines[-1] == "build cache 70GB (14GB reclaimable)"
    assert fake.removed == []


def test_list_calls_every_image_unknown_when_its_current_tag_cannot_be_computed(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name = next(iter(current))

    def broken(dockerfile: Path, name: str, args: Mapping[str, str] | None = None) -> str:
        raise OSError("the Dockerfile is gone")

    monkeypatch.setattr("relay_worker.images_hygiene.image_tag", broken)
    install(monkeypatch, Docker([(name, "aaaa", "1")]))
    assert main(["images", "list"]) == 0
    out = capsys.readouterr().out
    assert f"{name} aaaa unknown 2GB" in out.splitlines()
    assert "superseded" not in out


def test_an_untagged_image_under_a_sandbox_name_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    name = next(iter(current))
    fake = install(monkeypatch, Docker([(name, "<none>", "1"), (name, "aaaa", "2")]))
    assert main(["images", "prune"]) == 0
    assert fake.removed == [f"{name}:aaaa"]
    assert main(["images", "list"]) == 0
    assert "<none>" not in capsys.readouterr().out
