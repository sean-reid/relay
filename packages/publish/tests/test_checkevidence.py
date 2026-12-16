import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from bundle_fixture import REFERENCE, Bundle
from relay_cli.scope import scope
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter
from relay_domain.bundle import INDEX_FILE
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_json, load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.proof import (
    SCOPING_FILE,
    ProofCheck,
    ProofDocument,
    ProofTask,
    Rejects,
    Strength,
    held_out_digests,
)
from relay_domain.vetting import VETTING_FILE, vet
from relay_domain.vetting_mutate import MutatedTask
from relay_publish import checkevidence, pulltext
from relay_publish.checkevidence import Records
from relay_store.attachment import write_attachment
from relay_store.local import LocalStore

RUN = "0123456789abcdef"
REQUIREMENTS = [
    {"id": "reach", "text": "The reach function answers for every state."},
    {"id": "proof", "text": "The proof states the theorem as the owner wrote it."},
    {"id": "claims", "text": "Each claim in the paper maps to a lemma."},
    {"id": "pdf", "text": "The paper builds to a PDF."},
]
COVERS = {
    "rust-tests": ["reach"],
    "lean-build": ["proof"],
    "lean-challenge": ["proof"],
    "claim-map": ["claims"],
}


def _acceptance() -> tuple[bytes, AcceptanceManifest]:
    found: dict[str, Any] = load_json((REFERENCE / "acceptance.json").read_text())
    found["schema_version"] = "1.0"
    found["requirements"] = REQUIREMENTS
    for check in found["checks"]:
        check["covers"] = COVERS.get(check["id"], [])
    raw = json.dumps(found).encode()
    return raw, AcceptanceManifest.model_validate(found)


def _proved(manifest: RunManifest, classes: dict[str, str]) -> ProofDocument:
    """What `relay-controller prove --json` prints for the handoff."""
    rejects = Rejects(rejected=3, total=4, accepted=("empty-output",))
    tasks = []
    for task in manifest.tasks:
        checks = []
        for name in task.acceptance_checks:
            found = classes.get(name, "fails")
            weak = name == "rust-tests" and found == "fails"
            strength = (
                Strength.WEAK
                if weak
                else Strength.STRONG
                if found == "fails"
                else Strength.UNPROVEN
            )
            checks.append(
                ProofCheck(
                    id=name,
                    kind=CheckAdapter.LEAN_BUILD
                    if name.startswith("lean")
                    else CheckAdapter.COMMAND,
                    classification=found,
                    strength=strength,
                    guard=False,
                    ok=strength is not Strength.UNPROVEN,
                    exit_status=1,
                    reason="fixture",
                    seconds=1.0,
                    caution=None,
                    advice=None,
                    rejects=rejects if weak else None,
                )
            )
        proving = [c.strength for c in checks if c.strength is not Strength.UNPROVEN]
        weakest = (
            Strength.WEAK
            if Strength.WEAK in proving
            else Strength.STRONG
            if proving
            else Strength.UNPROVEN
        )
        tasks.append(
            ProofTask(id=task.id, strength=weakest, strength_reason="fixture", checks=tuple(checks))
        )
    return ProofDocument(
        schema_version="3.2",
        commit=manifest.source.commit,
        acceptance_sha256=hashlib.sha256(_acceptance()[0]).hexdigest(),
        manifest_sha256=manifest_hash(manifest),
        held_out_sha256={},
        proven=all(c.ok for t in tasks for c in t.checks),
        tasks=tuple(tasks),
    )


def _mutated(task: str, survivors: int) -> MutatedTask:
    mutations = [
        {
            "label": f"m{n}",
            "file": "src/lib.rs",
            "rule": "Answer for every state.",
            "outcome": "survived" if n < survivors else "rejected",
            **({} if n < survivors else {"rejected_by": "rust-tests"}),
        }
        for n in range(3)
    ]
    return MutatedTask.model_validate(
        {
            "task": task,
            "key": "k",
            "inputs": "i",
            "model": "some-model",
            "limit_usd": "1.00",
            "spent_usd": "0.10",
            "max_mutations": 5,
            "task_seconds": 60,
            "mutation_seconds": 60,
            "proposed": 3,
            "counted": ["rust-tests"],
            "mutations": mutations,
        }
    )


def _written(
    tmp_path: Path, classes: dict[str, str] | None = None, survivors: int = 2, scoped: bool = True
) -> dict[str, bytes]:
    """The three files the owner's commands leave in a handoff: acceptance, scoping, vetting."""
    raw, acceptance = _acceptance()
    manifest = _manifest()
    directory = tmp_path / "handoff"
    bundle = Bundle()
    bundle.files["acceptance.json"] = raw
    for path, content in bundle.files.items():
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(content)
    index = bundle.index()
    (directory / INDEX_FILE).write_text(index.model_dump_json())
    digest = hashlib.sha256(raw).hexdigest()
    mutated = (_mutated("rust-implementation", survivors),)
    record = vet(manifest, acceptance, digest, mutated=mutated)
    write_attachment(directory, VETTING_FILE, (record.model_dump_json(indent=2) + "\n").encode())
    names = ["acceptance.json", VETTING_FILE]
    if scoped:
        proof = _proved(manifest, classes or {}).model_copy(
            update={"held_out_sha256": held_out_digests(acceptance, index.files)}
        )
        proof_file = tmp_path / "proof.json"
        proof_file.write_text(proof.model_dump_json())
        assert not scope(directory, proof_file, [], allow_unproven=True).problems
        names.append(SCOPING_FILE)
    return {name: (directory / name).read_bytes() for name in names}


def _load(tmp_path: Path, files: dict[str, bytes]) -> Records:
    bundle = Bundle()
    bundle.files.update(files)
    store = LocalStore(tmp_path / "store")
    revision = bundle.store_in(store)
    return checkevidence.read(store, revision, store.manifest(revision))


def _records(tmp_path: Path, **kept: Any) -> Records:
    return _load(tmp_path, _written(tmp_path, **kept))


def _manifest() -> RunManifest:
    return RunManifest.model_validate(load_yaml((REFERENCE / "run.yaml").read_text()))


def _passed(name: str, commit: str) -> dict[str, Any]:
    return {"check_id": name, "outcome": "passed", "commit": commit * 40, "detail": ""}


def _data(manifest: RunManifest) -> dict[str, Any]:
    entries = [
        {
            "id": task.id,
            "record": {"state": "accepted"},
            "attempts": [
                {
                    "attempt_id": f"{task.id}-1",
                    "result": {"summary": "Add it."},
                    "checks": [_passed(c, "e") for c in task.acceptance_checks],
                }
            ],
        }
        for task in manifest.tasks
    ]
    names = list(dict.fromkeys(c for task in manifest.tasks for c in task.acceptance_checks))
    return {
        "run": {"run_id": RUN},
        "tasks": entries,
        "candidate": {
            "head": "d" * 40,
            "integrated": [
                {
                    "task_id": task.id,
                    "attempt_id": f"{task.id}-1",
                    "candidate_commit": "e" * 40,
                    "head": "d" * 40,
                }
                for task in manifest.tasks
            ],
            "checks": [_passed(c, "d") for c in names],
        },
    }


def test_each_requirement_gets_one_line_with_its_checks_proof_and_rejects(tmp_path: Path) -> None:
    assert checkevidence.lines(_records(tmp_path)) == [
        "What the checks prove, by requirement:",
        "- reach (The reach function answers for every state): "
        "rust-tests (fails at the source commit, rejects 3/4)",
        "- proof (The proof states the theorem as the owner wrote it): "
        "lean-build (fails at the source commit); "
        "lean-challenge (held out, fails at the source commit)",
        "- claims (Each claim in the paper maps to a lemma): claim-map (fails at the source commit)",
        "- pdf (The paper builds to a PDF): no check covers it",
        "Task rust-implementation: 2 mutations of a reference solution passed every check "
        "that counts.",
    ]


def test_checks_that_do_not_fail_at_the_source_are_not_called_failing(tmp_path: Path) -> None:
    classes = {
        "claim-map": "passes",
        "lean-build": "wrong_reason",
        "lean-challenge": "not_executed",
    }
    text = "\n".join(checkevidence.lines(_records(tmp_path, classes=classes)))
    assert "claim-map (passes at the source commit)" in text
    assert "lean-build (fails at the source commit for the wrong reason)" in text
    assert "lean-challenge (held out, was not executed when proved)" in text


def test_without_a_scoping_record_no_check_is_said_to_fail(tmp_path: Path) -> None:
    text = "\n".join(checkevidence.lines(_records(tmp_path, scoped=False)))
    assert "fails" not in text
    assert "rejects" not in text
    assert "- reach (The reach function answers for every state): rust-tests\n" in text
    assert checkevidence.NOT_PROVEN in text


def test_no_survivors_and_no_records_say_nothing(tmp_path: Path) -> None:
    shown = checkevidence.lines(_records(tmp_path, survivors=0))
    assert not any(line.startswith("Task ") for line in shown)
    assert checkevidence.lines(Records(None, None, False)) == []


def test_a_stale_scoping_record_beside_a_fresh_vetting_record_leaves_checks_unproven(
    tmp_path: Path,
) -> None:
    files = _written(tmp_path)
    files[SCOPING_FILE] = files[SCOPING_FILE].replace(b'"commit": "1', b'"commit": "2')
    records = _load(tmp_path, files)
    assert records.scoping is None
    assert records.vetting is not None
    shown = checkevidence.lines(records)
    assert checkevidence.NOT_PROVEN in shown
    assert "fails" not in "\n".join(shown)


@pytest.mark.parametrize("record", [SCOPING_FILE, VETTING_FILE])
def test_a_corrupt_record_is_dropped_and_never_raises(tmp_path: Path, record: str) -> None:
    files = _written(tmp_path)
    files[record] = b"{not json"
    records = _load(tmp_path, files)
    if record == VETTING_FILE:
        assert checkevidence.lines(records) == [checkevidence.NO_VETTING]
    else:
        assert records.scoping is None
        assert checkevidence.NOT_PROVEN in checkevidence.lines(records)


def test_a_vetting_record_for_other_acceptance_is_said_plainly(tmp_path: Path) -> None:
    files = _written(tmp_path)
    files["acceptance.json"] += b" "
    records = _load(tmp_path, files)
    assert records.vetting is None
    assert checkevidence.lines(records) == [checkevidence.NO_VETTING]


def test_survivors_show_even_when_no_requirements_were_listed(tmp_path: Path) -> None:
    records = _records(tmp_path)
    assert records.vetting is not None
    bare = records.vetting.model_copy(
        update={"requirements_listed": False, "tasks": (), "uncovered": ()}
    )
    assert checkevidence.lines(Records(records.scoping, bare, False)) == [
        "Task rust-implementation: 2 mutations of a reference solution passed every check "
        "that counts."
    ]


def test_requirements_past_the_listing_cap_are_counted_not_listed(tmp_path: Path) -> None:
    records = _records(tmp_path)
    assert records.vetting is not None
    extra = records.vetting.uncovered[0]
    many = records.vetting.model_copy(
        update={
            "uncovered": tuple(extra.model_copy(update={"id": f"extra-{n}"}) for n in range(12))
        }
    )
    shown = checkevidence.lines(Records(records.scoping, many, False))
    assert len([line for line in shown if line.startswith("- ")]) == 10
    assert "5 more requirements are in the full record." in shown


def test_a_requirement_with_sixty_checks_stays_inside_the_budget(tmp_path: Path) -> None:
    records = _records(tmp_path)
    assert records.vetting is not None
    task = records.vetting.tasks[0]
    covered = task.requirements[0]
    checks = tuple(
        covered.checks[0].model_copy(update={"id": f"check-{n}-" + "x" * 40}) for n in range(60)
    )
    wide = covered.model_copy(update={"checks": checks})
    many = records.vetting.model_copy(
        update={"tasks": (task.model_copy(update={"requirements": (wide,)}),)}
    )
    shown = checkevidence.lines(Records(records.scoping, many, False))
    assert "and 50 more checks" in "\n".join(shown)
    assert sum(len(line) for line in shown) < checkevidence.MAX_CHARS + 500


def test_requirements_are_dropped_with_a_count_when_the_budget_is_reached() -> None:
    entries = [f"- r{n}: " + "c" * 900 for n in range(10)]
    kept = checkevidence._within(entries, checkevidence.MAX_CHARS)
    assert len(kept) == 7
    assert kept[-1] == "4 more requirements are in the full record."


def test_written_records_reach_the_pull_request_body(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    bundle = Bundle()
    bundle.files.update(_written(tmp_path))
    revision = bundle.store_in(store)
    manifest = store.manifest(revision)
    shown = checkevidence.lines(checkevidence.read(store, revision, manifest))
    text = pulltext.body(_data(manifest), manifest, "", evidence=shown)
    assert "- reach (The reach function answers for every state): rust-tests (fails" in text
    assert "rejects 3/4" in text
    assert "lean-challenge (held out, fails at the source commit)" in text
    assert text.index(checkevidence.HEAD) < text.index(f"`agentctl report {RUN}`")


def test_a_bundle_with_neither_record_adds_nothing(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    revision = Bundle().store_in(store)
    read = checkevidence.read(store, revision, store.manifest(revision))
    assert checkevidence.lines(read) == []
