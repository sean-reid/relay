"""A run of Lean proof tasks and one code task, carried through the controller with every
container scripted, so that the combined check can be watched deciding what to reuse."""

import json
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from lean_fake import GOOD, FakeSandbox, Script, built
from lean_support import OWNER, T0

from bundle_fixture import seam
from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.lean_cache import LeanCache
from relay_controller.local import carry
from relay_controller.scripted import Script as Work
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.workspace import Workspace
from relay_domain.runs import RunRecord
from relay_store.local import LocalStore
from repo_fixture import Repo

IMAGE_A = "sha256:" + "a" * 64
IMAGE_B = "sha256:" + "b" * 64
DEFS = "import Mathlib\n\ndef double (n : Nat) : Nat := n + n\n"
ONE = "import Lib.Defs\n\ntheorem one (n : Nat) : double n = n + n := by\n  sorry\n"
TWO = "import Lib.Defs\nimport Lib.One\n\ntheorem two (n : Nat) : double n = n + n := by\n  sorry\n"
SOLO = "import Lib.Defs\n\ntheorem solo (n : Nat) : double n = n + n := by\n  sorry\n"
FILES = {
    "Lib/Defs.lean": DEFS,
    "Lib/One.lean": ONE,
    "Lib/Two.lean": TWO,
    "Lib/Solo.lean": SOLO,
}
PROOFS = {
    "one": ("Lib/One.lean", ONE.replace("sorry", "rfl")),
    "two": ("Lib/Two.lean", TWO.replace("sorry", "rfl")),
    "solo": ("Lib/Solo.lean", SOLO.replace("sorry", "rfl")),
}
LEAN_TASKS: list[dict[str, Any]] = [
    {"id": "one", "kind": "lean_proof", "proof_file": "Lib/One.lean", "theorem": "one"},
    {
        "id": "two",
        "kind": "lean_proof",
        "proof_file": "Lib/Two.lean",
        "theorem": "two",
        "depends_on": ["one"],
    },
    {"id": "solo", "kind": "lean_proof", "proof_file": "Lib/Solo.lean", "theorem": "solo"},
]
CODE_TASK = {
    "id": "docs",
    "kind": "code",
    "goal": "Write the notes.",
    "writable_paths": ["docs/**"],
    "checks": ["notes-exist"],
}
NOTES_CHECK = {"id": "notes-exist", "argv": ["true"], "timeout_seconds": 30}


class Shell:
    """The sandbox of the environment the code task's check runs in; it counts its runs."""

    def __init__(self) -> None:
        self.runs = 0

    def settings(self) -> dict[str, object]:
        return {}

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(self, argv: Any, tree: Path, **kwargs: Any) -> Any:
        from relay_controller.container_start import Finished

        self.runs += 1
        kwargs["log"].write_bytes(b"")
        return Finished(0)


class Lean(FakeSandbox):
    """The Lean sandbox: it passes every proof, reports the image `image` and starts counting
    the containers it was given."""

    def __init__(self, image: str | None = IMAGE_A) -> None:
        super().__init__(
            built(image=IMAGE_A), Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
        )
        self.image: str | None = image
        self.unreadable = False
        self.warms = 0

    def run_finished(self, argv: Any, tree: Path, **kwargs: Any) -> Any:
        if argv[3] != "warm":
            return super().run_finished(argv, tree, **kwargs)
        from relay_controller.container_start import Finished

        self.warms += 1
        files, out = kwargs["files"], kwargs["out"]
        for index, module in enumerate(json.loads(files["Upstream.json"].read_text())):
            found = out / "oleans" / (module.replace(".", "/") + ".olean")
            found.parent.mkdir(parents=True, exist_ok=True)
            found.write_bytes(b"olean:" + files[f"trusted-{index}.lean"].read_bytes())
        return Finished(0, False, IMAGE_A)

    def image_id(self) -> str | None:
        if self.unreadable:
            raise RuntimeError("docker is not answering")
        return self.image


def spec_of(tmp_path: Path, tasks: list[dict[str, Any]], checks: list[dict[str, Any]]) -> Path:
    directory = tmp_path / "spec"
    directory.mkdir()
    (directory / "brief.md").write_text("# Goal\n\nProve it.\n")
    path = directory / "spec.yaml"
    path.write_text(
        yaml.safe_dump({"brief": "brief.md", "tasks": tasks, "checks": checks}, sort_keys=False)
    )
    return path


def submitted(tmp_path: Path, repo: Repo, store: LocalStore, code: bool = False) -> str:
    """The run of the three proof tasks, with the code task as well when `code` is set."""
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("add the project")
    tasks: list[dict[str, Any]] = [*LEAN_TASKS, *([CODE_TASK] if code else [])]
    out = tmp_path / "handoff"
    done = initialize(spec_of(tmp_path, tasks, [NOTES_CHECK]), out, repo.root)
    assert done.problems == []
    prepared = prepare(out, repo.root)
    assert prepared.ready, prepared.problems
    assert prepared.manifest is not None
    ceiling = str(prepared.manifest.budget.gross_ceiling_usd)
    run_id = submit(out, store, store, OWNER, T0, approve_ceiling=ceiling).run.run_id
    shutil.rmtree(out)
    return run_id


def work(code: bool = False) -> Work:
    steps = {name: (Step(write={path: text}),) for name, (path, text) in PROOFS.items()}
    if code:
        steps["docs"] = (Step(write={"docs/notes.md": "notes\n"}),)
    return Work(tasks=steps)


def carried(
    store: LocalStore,
    run_id: str,
    clock: Callable[[], datetime],
    lean: Lean,
    shell: Shell | None = None,
    code: bool = False,
    enduring: bool = False,
) -> RunRecord:
    boxes = Sandboxes(shell) if shell is not None else Sandboxes()
    boxes._built["lean@4.36.0"] = lean
    script = work(code)

    def make(workspace: Workspace) -> ScriptedWorker:
        return ScriptedWorker(script, workspace.commit_all)

    return carry(
        *seam(store),
        run_id,
        make,
        clock,
        runner=ContainerRunner(boxes, LeanCache(store.root.parent / "lean-cache")),
        scripted=True,
        enduring=enduring,
    )


def attempt_file(store: LocalStore, run_id: str, task_id: str) -> Path:
    return store.root / "runs" / run_id / "tasks" / task_id / "attempts" / "1" / "attempt.json"


def rewrite(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
