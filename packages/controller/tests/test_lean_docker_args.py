"""The arguments the two Lean containers are created with, as the sandbox really builds them."""

import os
from pathlib import Path
from typing import Any

import pytest
from lean_support import lean

from relay_controller import container, sandbox_memory
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, shared_steps

GOOD = "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Run build and verify against a stand-in for docker, and return each `create`."""
    calls: list[list[str]] = []

    def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "info":
            return str(64 << 30)
        if args[0] == "create":
            calls.append(list(args))
        return '["PATH=/usr/bin"]'

    def start(name: str, timeout_seconds: float, log: Path, max_log_bytes: int) -> Finished:
        args = calls[-1]
        out = next(a for a in args if a.endswith("target=/relay/out")).split("source=")[1]
        out_dir = Path(out.split(",")[0])
        if "build" in args:
            (out_dir / "proof.export").write_bytes(b"{}\n")
        else:
            (out_dir / "verdict.txt").write_text(GOOD)
        log.write_bytes(b"")
        return Finished(0)

    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "no-meminfo")
    monkeypatch.setattr(container, "docker", docker)
    monkeypatch.setattr(container, "start", start)
    boxes = Sandboxes(build=lambda dockerfile, name, seconds: f"{name}:test")
    tree = tmp_path / "tree"
    (tree / "Proofs").mkdir(parents=True)
    (tree / "Proofs/A.lean").write_text("theorem t : True := trivial\n")
    trusted = tmp_path / "Trusted.lean"
    trusted.write_text("theorem t : True := by\n  sorry\n")
    plan = shared_steps(
        [
            lean("lean_build", 600),
            lean("lean_challenge", 700),
            lean("lean_axioms", 800, allowed_axioms=["propext"]),
            lean("lean_recheck", 900),
        ]
    )
    assert isinstance(plan, Plan)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner = LeanContainers(boxes.get("lean@4.36.0"))
    export, step = runner.build(plan, tree, trusted, scratch, scratch / "b.log")
    assert export is not None, step
    runner.verify(plan, export, trusted, scratch, scratch / "v.log")
    return calls


def after(args: list[str], flag: str) -> list[str]:
    """Every value that follows `flag`."""
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def mounts(args: list[str]) -> dict[str, tuple[str, bool]]:
    found: dict[str, tuple[str, bool]] = {}
    for option in after(args, "--mount"):
        fields = {f.partition("=")[0]: f.partition("=")[2] for f in option.split(",")}
        found[fields["target"]] = (fields["source"], "readonly" not in fields)
    return found


def test_both_containers_are_created_with_the_full_set_of_restrictions(
    created: list[list[str]],
) -> None:
    assert len(created) == 2
    for args in created:
        assert after(args, "--network") == ["none"]
        assert after(args, "--memory") == ["10g"]
        assert after(args, "--memory-swap") == ["10g"]
        assert after(args, "--cap-drop") == ["ALL"]
        assert after(args, "--security-opt") == ["no-new-privileges"]
        assert "--read-only" in args
        assert "--init" in args
        assert after(args, "--pids-limit") == ["512"]
        assert after(args, "--user") == [f"{os.getuid()}:{os.getgid()}"]
        assert os.getuid() != 0
        tmpfs = after(args, "--tmpfs")
        assert "/tmp:rw,nosuid,nodev,exec,mode=1777,size=3g" in tmpfs
        assert any(entry.endswith("size=256m") for entry in tmpfs)
        assert after(args, "--workdir") == ["/work"]


def test_the_inputs_are_read_only_and_each_step_has_its_own_directories(
    created: list[list[str]],
) -> None:
    build, verify = (mounts(args) for args in created)
    for found in (build, verify):
        for target, (_, writable) in found.items():
            assert writable == (target in ("/relay/out", "/work")), target
    assert set(build) == {"/relay/out", "/relay/in/Proof.lean", "/relay/in/Trusted.lean", "/work"}
    assert set(verify) == {
        "/relay/out",
        "/relay/in/proof.export",
        "/relay/in/Trusted.lean",
        "/work",
    }
    assert build["/relay/out"][0] != verify["/relay/out"][0]
    assert build["/work"][0] != verify["/work"][0]


def test_only_the_export_reaches_the_verify_container_from_the_build(
    created: list[list[str]],
) -> None:
    build, verify = (mounts(args) for args in created)
    assert Path(verify["/relay/in/proof.export"][0]).name == "proof.export"
    assert Path(verify["/relay/in/proof.export"][0]).parent != Path(build["/relay/out"][0])
    assert not {Path(source).parent for source, _ in verify.values()} & {
        Path(build["/relay/out"][0]),
        Path(build["/work"][0]),
    }


def test_the_image_and_the_command_come_last_with_no_credentials_in_the_environment(
    created: list[list[str]],
) -> None:
    for args in created:
        assert "--" in args
        tail = args[args.index("--") + 1 :]
        assert tail[:3] == ["python3", "-I", "/opt/relay-lean/driver.py"]
        assert not any("TOKEN" in a or "GATEWAY" in a for a in args)
    first: Any = created[0]
    assert "relay-lean-sandbox:test" in first
