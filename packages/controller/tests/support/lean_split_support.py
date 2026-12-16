"""A prepared handoff whose proof task may split, and the plan a scripted worker returns for it."""

import shutil
from pathlib import Path
from typing import Any

import yaml
from lean_support import T0

from relay_cli.carry import CarryFrom
from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.scripted import Script, Step
from relay_domain.events import Actor, ActorKind
from relay_domain.results import ResultStatus
from relay_domain.splitting import SplitPlan
from relay_store.local import LocalStore
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
DEFS = "def double (n : Nat) : Nat := n + n\n"
BIG = "import Lib.Defs\n\ntheorem big (n : Nat) : double n + double n = 4 * n := by\n  sorry\n"
FIRST = "import Lib.Defs\n\ntheorem first (n : Nat) : double n = n + n := by\n  sorry\n"
SECOND = (
    "import Lib.Defs\nimport Proofs.First\n\n"
    "theorem second (n : Nat) : double n + double n = 4 * n := by\n  sorry\n"
)
FIRST_PROOF = FIRST.replace("sorry", "rfl")
SECOND_PROOF = SECOND.replace("sorry", "have h := first n\n  omega")
BIG_PROOF = (
    "import Lib.Defs\n\n"
    "theorem first (n : Nat) : double n = n + n := rfl\n\n"
    "theorem second (n : Nat) : double n + double n = 4 * n := by\n"
    "  have h := first n\n  omega\n\n"
    "theorem big (n : Nat) : double n + double n = 4 * n := second n\n"
)
TOO_BIG = Step(status=ResultStatus.FAILED, summary="two lemmas, then the theorem", too_big=True)


def step(name: str, statement: str, axioms: list[str] | None = None, **more: Any) -> dict[str, Any]:
    return {
        "id": name,
        "goal": f"Prove {name}.",
        "writable_paths": [f"Proofs/{name.title()}.lean"],
        "lemma": {
            "proof_file": f"Proofs/{name.title()}.lean",
            "theorem": name,
            "statement": statement,
            **({} if axioms is None else {"allowed_axioms": axioms}),
        },
        **more,
    }


def plan(first_axioms: list[str] | None = None) -> SplitPlan:
    """The plan of the task `big`: two lemmas, the second importing the first, and the join."""
    tasks = [
        step("first", FIRST, first_axioms),
        step("second", SECOND, depends_on=["first"]),
        {
            "id": "join",
            "goal": "Prove big from the lemmas.",
            "writable_paths": ["Proofs/Big.lean"],
            "depends_on": ["first", "second"],
            "approved_checks": [
                "big-builds",
                "big-statement",
                "big-axioms",
                "big-kernel",
            ],
        },
    ]
    return SplitPlan.model_validate({"parent": "big", "summary": "two lemmas", "tasks": tasks})


def script(
    first: tuple[str, ...] = (FIRST_PROOF,),
    planned: SplitPlan | None = None,
    join: str = BIG_PROOF,
) -> Script:
    return Script(
        tasks={
            "big": (TOO_BIG,),
            "big-first": tuple(Step(write={"Proofs/First.lean": text}) for text in first),
            "big-second": (Step(write={"Proofs/Second.lean": SECOND_PROOF}),),
            "big-join": (Step(write={"Proofs/Big.lean": join}),),
        },
        plans={"big": planned or plan()},
    )


def submit_split_proof(
    repo: Repo,
    store: LocalStore,
    tmp_path: Path,
    carry_from: CarryFrom | None = None,
    name: str = "handoff",
) -> str:
    """Prepare and submit a proof task that may split, over a checkout that holds its statement
    and the definitions the statement imports. A checkout that holds them already is left as it is."""
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    if not (repo.root / "Proofs" / "Big.lean").exists():
        repo.write("Lib/Defs.lean", DEFS)
        repo.write("Proofs/Big.lean", BIG)
        repo.commit("add the statement")
    spec = tmp_path / f"spec-{name}" / "spec.yaml"
    spec.parent.mkdir()
    (spec.parent / "brief.md").write_text("# Goal\n\nProve big.\n")
    task = {
        "id": "big",
        "kind": "lean_proof",
        "proof_file": "Proofs/Big.lean",
        "theorem": "big",
        "writable_paths": ["Proofs/**"],
        "may_split": True,
        "budget_usd": "3.00",
    }
    spec.write_text(yaml.safe_dump({"brief": "brief.md", "tasks": [task]}, sort_keys=False))
    out = tmp_path / name
    assert initialize(spec, out, repo.root).problems == []
    prepared = prepare(out, repo.root, carry_from=carry_from)
    assert prepared.ready, prepared.problems
    run_id = submit(out, store, store, OWNER, T0).run.run_id
    shutil.rmtree(out)
    return run_id
