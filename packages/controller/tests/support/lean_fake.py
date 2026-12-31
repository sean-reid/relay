"""A scripted stand-in for the Lean sandbox, and the checks that run through it."""

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from lean_support import lean

from relay_controller import sandbox_tree
from relay_controller.container import DockerSandbox, Mount
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_digest import THEOREM
from relay_controller.lean_steps import Plan, shared_steps
from relay_controller.sandbox_memory import MemoryLimit
from relay_controller.scratch_watch import Watched
from relay_domain.acceptance import CheckDefinition

GOOD = "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"


@dataclass
class Script:
    """What one container does: its exit, what it leaves in /relay/out, or what it raises."""

    status: int | None = 0
    oom: bool = False
    writes: dict[str, bytes] = field(default_factory=dict)
    raises: Exception | None = None
    phase: bool = False
    image: str | None = None
    limit: MemoryLimit | None = None


class FakeSandbox:
    """Stands in for the sandbox of the Lean environment; each call takes the next script."""

    def __init__(
        self, build: Script, verify: Script | None = None, trust: Script | None = None
    ) -> None:
        self.scripts = {
            "trust": trust or Script(writes={"targets.json": b'[["t"]]'}, image=build.image),
            "build": build,
            "verify": verify or Script(writes={"verdict.txt": GOOD.encode()}),
        }
        self.calls: list[dict[str, Any]] = []
        self.memory = "10g"

    def compile_inputs(self, env: dict[str, str]) -> dict[str, str]:
        return dict(env)

    def settings(self) -> dict[str, object]:
        return {"memory": self.memory}

    def run_finished(
        self,
        argv: list[str],
        tree: Path,
        *,
        env: dict[str, str],
        files: dict[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> Finished:
        step = argv[3]
        self.calls.append(
            {"step": step, "argv": argv, "files": files, "out": out, "tree": tree, "env": env}
        )
        script = self.scripts[step]
        if script.raises is not None:
            raise script.raises
        if step == "trust" and script.status == 0:
            (out / "oleans").mkdir()
            if "Upstream.json" in files:
                for index, module in enumerate(json.loads(files["Upstream.json"].read_text())):
                    found = out / "oleans" / (module.replace(".", "/") + ".olean")
                    found.parent.mkdir(parents=True, exist_ok=True)
                    found.write_bytes(b"olean:" + files[f"trusted-{index}.lean"].read_bytes())
        for name, data in script.writes.items():
            asked = step == "verify" and THEOREM in files and data == GOOD.encode()
            said = b"theorem=" + files[THEOREM].read_bytes() + b"\n" if asked else b""
            (out / name).write_bytes(data + said)
        marker = "relay-phase candidate\n" if script.phase else ""
        log.write_bytes(f"{marker}relay-time {step} 1.0s\nsome {step} output\n".encode())
        return Finished(script.status, script.oom, script.image, limit=script.limit)


EXPORT = {"proof.export": b'{"meta":{}}\n'}


def built(**changes: Any) -> Script:
    fields: dict[str, Any] = {"writes": dict(EXPORT)}
    return Script(**(fields | changes))


class Contained(DockerSandbox):
    """The real sandbox with each container played by a script, so what a container leaves is
    checked and merged as a real one's. `core` has the verify container leave a core dump over
    the size limit; `unreadable` has this machine fail with that errno to read what it left."""

    def __init__(self, *scripts: Script, core: bool = False, unreadable: int | None = None) -> None:
        super().__init__("img", max_bytes=1 << 16)
        self.scripted = FakeSandbox(*scripts)
        self.core = core
        self.unreadable = unreadable

    def _launch(
        self,
        argv: Sequence[str],
        mounts: Sequence[Mount],
        env: Mapping[str, str],
        network: str,
        timeout_seconds: float,
        log: Path,
        watched: Watched | None = None,
        plain: bool = False,
    ) -> Finished:
        held = {mount.target: mount.source for mount in mounts}
        given = "/relay/in/"
        finished = self.scripted.run_finished(
            list(argv),
            held["/work"],
            env=dict(env),
            files={t.removeprefix(given): p for t, p in held.items() if t.startswith(given)},
            out=held["/relay/out"],
            gateway_port=None,
            timeout_seconds=timeout_seconds,
            log=log,
        )
        if self.core and argv[3] == "verify":
            (held["/work"] / "core").write_bytes(b"x" * ((1 << 16) + 1))
        return finished

    def run_finished(self, argv: Sequence[str], tree: Path, **kwargs: Any) -> Finished:
        error = self.unreadable
        if error is None or argv[3] != "verify":
            return super().run_finished(argv, tree, **kwargs)

        def fail(path: Path) -> None:
            raise OSError(error, os.strerror(error), str(path))

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(sandbox_tree, "open_up", fail)
            return super().run_finished(argv, tree, **kwargs)


def make_plan() -> Plan:
    found = shared_steps(
        [
            lean("lean_build", 600),
            lean("lean_challenge", 700),
            lean("lean_axioms", 800, allowed_axioms=["propext"]),
            lean("lean_recheck", 900),
        ]
    )
    assert found is not None
    return found


def make_tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "Proofs").mkdir(parents=True)
    (root / "Proofs/A.lean").write_text("theorem t : True := trivial\n")
    return root


def make_trusted(tmp_path: Path) -> Path:
    path = tmp_path / "Trusted.lean"
    path.write_text("theorem t : True := by\n  sorry\n")
    return path


def runner_for(sandbox: FakeSandbox | DockerSandbox) -> ContainerRunner:
    boxes = Sandboxes()
    boxes._built["lean@4.36.0"] = sandbox
    return ContainerRunner(boxes)


def proof_checks(
    tmp_path: Path, name: str, proof_file: str, text: str = "theorem t : True := by\n  sorry\n"
) -> tuple[list[CheckDefinition], dict[str, dict[str, Path]]]:
    source = tmp_path / f"{name}.lean"
    source.write_text(text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    base = {"proof_file": proof_file}
    checks = [
        lean("lean_build", 600, id=f"{name}-build", **base),
        lean(
            "lean_challenge",
            700,
            id=f"{name}-challenge",
            target=f"t/{name}.lean",
            target_sha256=digest,
            **base,
        ),
        lean("lean_axioms", 800, id=f"{name}-axioms", allowed_axioms=["propext"], **base),
        lean("lean_recheck", 900, id=f"{name}-recheck", **base),
    ]
    return checks, {f"{name}-challenge": {f"t/{name}.lean": source}}


def check(tmp_path: Path, tree: Path, sandbox: FakeSandbox) -> list[Any]:
    checks, files = proof_checks(tmp_path, "a", "Proofs/A.lean")
    return list(
        run_all_checks(
            checks, tree, "c" * 40, tmp_path / "run", "evidence", runner_for(sandbox), files
        )
    )
