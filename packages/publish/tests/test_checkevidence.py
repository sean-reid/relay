import hashlib
import json
from pathlib import Path
from typing import Any

from bundle_fixture import REFERENCE, Bundle
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_json, load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.proof import (
    SCOPING_FILE,
    Rejects,
    ScopedCheck,
    ScopedTask,
    ScopingRecord,
    Strength,
)
from relay_domain.vetting import VETTING_FILE, VettingRecord, vet
from relay_domain.vetting_mutate import MutatedTask
from relay_publish import checkevidence, pulltext
from relay_publish.checkevidence import Records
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


def _scoped(
    manifest: RunManifest, raw: bytes, classifications: dict[str, str], rejects: dict[str, Rejects]
) -> ScopingRecord:
    tasks = []
    for task in manifest.tasks:
        checks = tuple(
            ScopedCheck(
                id=name,
                kind="lean_build" if name.startswith("lean") else "command",
                classification=classifications.get(name, "fails"),
                strength=Strength.WEAK
                if name in rejects
                else Strength.STRONG
                if classifications.get(name, "fails") == "fails"
                else Strength.UNPROVEN,
                guard=False,
                exit_status=1,
                caution=None,
                rejects=rejects.get(name),
            )
            for name in task.acceptance_checks
        )
        weakest = (
            Strength.WEAK
            if any(c.strength is Strength.WEAK for c in checks)
            else Strength.STRONG
            if any(c.strength is Strength.STRONG for c in checks)
            else Strength.UNPROVEN
        )
        tasks.append(
            ScopedTask(
                id=task.id,
                kind=task.kind,
                tier="standard",
                route_policy=task.route_policy,
                model_budget_usd=task.model_budget_usd,
                chosen_by="default",
                strength=weakest,
                strength_reason="fixture",
                checks=checks,
            )
        )
    return ScopingRecord(
        schema_version="1.2",
        commit=manifest.source.commit,
        acceptance_sha256=hashlib.sha256(raw).hexdigest(),
        manifest_sha256=manifest_hash(manifest),
        proven=True,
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


def _records(
    classifications: dict[str, str] | None = None, survivors: int = 2, scoped: bool = True
) -> tuple[Records, bytes, bytes | None]:
    raw, acceptance = _acceptance()
    manifest = _manifest()
    digest = hashlib.sha256(raw).hexdigest()
    rejects = {"rust-tests": Rejects(rejected=3, total=4, accepted=("empty-output",))}
    scoping = _scoped(manifest, raw, classifications or {}, rejects) if scoped else None
    vetting = vet(
        manifest, acceptance, digest, mutated=(_mutated("rust-implementation", survivors),)
    )
    data = None if scoping is None else _json(scoping)
    return Records(scoping, vetting, False), _json(vetting), data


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


def _json(record: ScopingRecord | VettingRecord) -> bytes:
    found = record.model_dump(mode="json")
    if isinstance(record, ScopingRecord):
        for task in found["tasks"]:
            task.pop("fakes", None)
    return (json.dumps(found) + "\n").encode()


def test_each_requirement_gets_one_line_with_its_checks_proof_and_rejects() -> None:
    records, _, _ = _records()
    assert checkevidence.lines(records) == [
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


def test_a_check_that_passes_at_the_source_is_not_called_failing() -> None:
    records, _, _ = _records({"claim-map": "passes"})
    assert "claim-map (passes at the source commit)" in "\n".join(checkevidence.lines(records))


def test_without_a_scoping_record_no_check_is_said_to_fail() -> None:
    records, _, _ = _records(scoped=False)
    text = "\n".join(checkevidence.lines(records))
    assert "fails" not in text
    assert "rejects" not in text
    assert "- reach (The reach function answers for every state): rust-tests\n" in text
    assert checkevidence.NOT_PROVEN in text


def test_no_survivors_and_no_vetting_say_nothing() -> None:
    records, _, _ = _records(survivors=0)
    assert not any(line.startswith("Task ") for line in checkevidence.lines(records))
    assert checkevidence.lines(Records(None, None, False)) == []


def test_a_vetting_record_of_another_handoff_is_said_plainly() -> None:
    assert checkevidence.lines(Records(None, None, True)) == [checkevidence.NO_VETTING]


def test_requirements_past_the_listing_cap_are_counted_not_listed() -> None:
    records, _, _ = _records()
    assert records.vetting is not None
    many = records.vetting.model_copy(
        update={
            "uncovered": tuple(
                records.vetting.uncovered[0].model_copy(update={"id": f"extra-{n}"})
                for n in range(12)
            )
        }
    )
    shown = checkevidence.lines(Records(records.scoping, many, False))
    assert len([line for line in shown if line.startswith("- ")]) == 10
    assert "5 more requirements are in the full record." in shown


def test_written_records_reach_the_pull_request_body(tmp_path: Path) -> None:
    raw, _ = _acceptance()
    _, vetting, scoping = _records()
    assert scoping is not None
    bundle = Bundle()
    bundle.files["acceptance.json"] = raw
    bundle.files[SCOPING_FILE] = scoping
    bundle.files[VETTING_FILE] = vetting
    store = LocalStore(tmp_path / "store")
    revision = bundle.store_in(store)
    manifest = store.manifest(revision)
    shown = checkevidence.lines(checkevidence.read(store, revision, manifest))
    assert shown[0] == checkevidence.HEAD
    text = pulltext.body(_data(manifest), manifest, "", evidence=shown)
    assert "- reach (The reach function answers for every state): rust-tests (fails" in text
    assert "rejects 3/4" in text
    assert "lean-challenge (held out, fails at the source commit)" in text
    assert text.index(checkevidence.HEAD) < text.index(f"`agentctl report {RUN}`")


def test_records_written_for_other_acceptance_are_not_read(tmp_path: Path) -> None:
    raw, _ = _acceptance()
    _, vetting, scoping = _records()
    bundle = Bundle()
    bundle.files["acceptance.json"] = raw + b" "
    bundle.files[SCOPING_FILE] = scoping or b""
    bundle.files[VETTING_FILE] = vetting
    store = LocalStore(tmp_path / "store")
    revision = bundle.store_in(store)
    read = checkevidence.read(store, revision, store.manifest(revision))
    assert read.scoping is None
    assert read.vetting is None
    assert checkevidence.lines(read) == [checkevidence.NO_VETTING]


def test_a_bundle_with_neither_record_adds_nothing(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    revision = Bundle().store_in(store)
    read = checkevidence.read(store, revision, store.manifest(revision))
    assert checkevidence.lines(read) == []
