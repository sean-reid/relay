"""A chain of project modules, a compiling stand-in for the Lean sandbox, and a plan over them."""

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from lean_fake import GOOD, FakeSandbox, Script, built, make_tree, make_trusted
from lean_support import lean

from relay_controller.container_start import Finished
from relay_controller.lean_cache import LeanCache, olean_path
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, shared_steps
from relay_domain.acceptance import CheckDefinition

IMAGE = "sha256:" + "a" * 64
BASE = "def a : Nat := 1\n"
MIDDLE = "import Lib.Base\n\ndef b : Nat := a + 1\n"
TOP = "import Lib.Middle\n\ntheorem top : b = 2 := by\n  sorry\n"
TOP_PROVED = "import Lib.Middle\n\ntheorem top : b = 2 := by\n  rfl\n"
MODULES = ("Lib.Base", "Lib.Middle", "Lib.Top")
SOURCES = {"Lib.Base": BASE, "Lib.Middle": MIDDLE, "Lib.Top": TOP}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def upstream(sources: dict[str, str] | None = None) -> list[dict[str, str]]:
    found = SOURCES | (sources or {})
    return [
        {
            "module": module,
            "path": module.replace(".", "/") + ".lean",
            "sha256": sha(found[module]),
            **({"owner": "top"} if module == "Lib.Top" else {}),
        }
        for module in MODULES
    ]


def definitions(sources: dict[str, str] | None = None) -> list[CheckDefinition]:
    return [
        lean("lean_build", 600),
        lean("lean_challenge", 700, upstream=upstream(sources)),
        lean("lean_axioms", 800, allowed_axioms=["propext"]),
        lean("lean_recheck", 900),
    ]


def olean_of(source: bytes) -> bytes:
    return b"olean:" + hashlib.sha256(source).digest()


@dataclass
class Held:
    """The files of a task: the trusted copies, the candidate's tree and the logs."""

    plan: Plan
    checks: list[CheckDefinition]
    tree: Path
    trusted: Path
    logs: dict[str, Path]


def held(tmp_path: Path, sources: dict[str, str] | None = None, proof: str = TOP_PROVED) -> Held:
    """A task whose trusted copies are `SOURCES` with `sources` over them and whose tree has the
    fixed modules as they are and the owned one proved."""
    found = SOURCES | (sources or {})
    copies = tmp_path / "held"
    copies.mkdir(parents=True, exist_ok=True)
    tree = make_tree(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tree / "Lib").mkdir(exist_ok=True)
    paths = []
    for module in MODULES:
        (copies / f"{module}.lean").write_text(found[module])
        paths.append(copies / f"{module}.lean")
        text = proof if module == "Lib.Top" else found[module]
        (tree / (module.replace(".", "/") + ".lean")).write_text(text)
    checks = definitions(sources)
    plan = shared_steps(checks)
    assert plan is not None
    logs = {item.id: tmp_path / f"{item.id}.log" for item in checks}
    return Held(
        replace(plan, trusted_upstream=tuple(paths)), checks, tree, make_trusted(tmp_path), logs
    )


def fill(sandbox: "Compiling", cache: "LeanCache", task: Held) -> int:
    """Put the modules of `task` in `cache`, as a run's warm step does."""
    return LeanContainers(sandbox, cache).warm(task.plan)  # type: ignore[arg-type]


class Call(TypedDict):
    """What one container was given."""

    step: str
    files: NotRequired[dict[str, Path]]
    cached: NotRequired[list[int] | None]
    bytes: NotRequired[dict[str, bytes]]
    writable: NotRequired[list[str]]


class Compiling(FakeSandbox):
    """The scripted sandbox, whose trust and warm containers leave a compiled file for each
    module they were not given one for, a function of that module's source."""

    def __init__(self, image: str | None = IMAGE) -> None:
        super().__init__(
            built(image=IMAGE),
            Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE),
            Script(writes={"targets.json": b'[["t"]]'}, image=IMAGE),
        )
        self.image = image
        self.compiled: list[tuple[str, list[str]]] = []
        self.all_calls: list[Call] = []

    def image_id(self) -> str | None:
        return self.image

    def run_finished(
        self, argv: list[str], tree: Path, *, files: dict[str, Path], out: Path, **kwargs: Any
    ) -> Finished:
        step = argv[3]
        listed = files.get("Cached.json")
        self.all_calls.append(
            {
                "step": step,
                "files": dict(files),
                "cached": json.loads(listed.read_text()) if listed else None,
                "bytes": {
                    name: path.read_bytes()
                    for name, path in files.items()
                    if name.startswith("cached-")
                },
                "writable": [
                    name
                    for name, path in files.items()
                    if name.startswith("cached-") and path.stat().st_mode & 0o222
                ],
            }
        )
        if step not in ("trust", "warm"):
            return super().run_finished(argv, tree, files=files, out=out, **kwargs)
        finished = Finished(0, False, IMAGE)
        if step == "trust":
            finished = super().run_finished(argv, tree, files=files, out=out, **kwargs)
        modules = json.loads(files["Upstream.json"].read_text())
        given = {
            int(name.removeprefix("cached-").removesuffix(".olean")): path
            for name, path in files.items()
            if name.startswith("cached-")
        }
        (out / "oleans").mkdir(exist_ok=True)
        made = []
        for index, module in enumerate(modules):
            target = out / "oleans" / olean_path(module)
            target.parent.mkdir(parents=True, exist_ok=True)
            if index in given:
                target.write_bytes(given[index].read_bytes())
            else:
                target.write_bytes(olean_of(files[f"trusted-{index}.lean"].read_bytes()))
                made.append(module)
        self.compiled.append((step, made))
        return finished
