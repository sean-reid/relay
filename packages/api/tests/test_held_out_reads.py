"""Run detail and both reports show no more of a held-out check than the attempt route does."""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from idp_fixture import FakeIdp
from local_api import local_api

from api_server import call
from bundle_fixture import HELD_OUT, Bundle, file_evidence, submit_stored
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.events import Actor, ActorKind
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import (
    AttemptRecord,
    CandidateRecord,
    CarriedFrom,
    CheckRecord,
    TaskRecord,
)
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore
from relay_store.report import build
from relay_store.report_held_out import Withheld

SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
SCRIPT = "heldout/iso-tests/checks/hidden.sh"
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
EARLIER = "11111111-2222-4333-8444-555555555555"

CHECKS = {
    "unit": CheckAdapter.COMMAND,
    "hidden": CheckAdapter.COMMAND,
    "proof-build": CheckAdapter.LEAN_BUILD,
    "proof-statement": CheckAdapter.LEAN_CHALLENGE,
    "proof-axioms": CheckAdapter.LEAN_AXIOMS,
    "proof-recheck": CheckAdapter.LEAN_RECHECK,
}
HELD = ("hidden", "proof-statement", "proof-axioms", "proof-recheck")
SHOWN = ("unit", "proof-build")
BLANKED = ("argv", "output", "output_sha256", "input_digest", "fingerprint")
KEPT = ("check_id", "adapter", "outcome", "exit_status", "detail", "commit", "version")


def digest(check_id: str, what: str) -> str:
    return hashlib.sha256(f"{check_id} {what}".encode()).hexdigest()


def group_digest(check_id: str) -> str:
    """The Lean checks of one proof are verified together and share a digest."""
    return digest("proof" if check_id.startswith("proof") else check_id, "inputs")


def record(check_id: str) -> CheckRecord:
    adapter = CHECKS[check_id]
    return CheckRecord(
        check_id=check_id,
        version=1,
        adapter=adapter,
        outcome=CheckOutcome.FAILED,
        commit="a" * 40,
        argv=("run", f"argv-of-{check_id}") if adapter is CheckAdapter.COMMAND else (),
        exit_status=1,
        detail=f"{check_id} failed",
        output=f"evidence/output-of-{check_id}.log",
        output_sha256=digest(check_id, "output"),
        held_out=check_id == "hidden",
        input_digest=group_digest(check_id),
        fingerprint=digest(check_id, "fingerprint"),
    )


def secrets() -> list[str]:
    """Every value of a held-out check's record or files that no response may hold."""
    found = [SCRIPT, HELD_OUT]
    for check_id in HELD:
        item = record(check_id)
        found += [f"output-of-{check_id}"]
        found += [digest(check_id, what) for what in ("output", "fingerprint")]
        found += [group_digest(check_id)]
        found += list(item.argv[1:])
    return found


class Held(Bundle):
    """A bundle with a held-out command check, and a held-out Lean challenge with its siblings."""

    def __init__(self) -> None:
        super().__init__()
        run = yaml.safe_load((SLICE / "run.yaml").read_text())
        run["tasks"] = run["tasks"][:1]
        run["tasks"][0]["acceptance_checks"] = list(CHECKS)
        run["tasks"][0]["writable_paths"] = ["src/**", "Proof.lean"]
        lean = {
            "version": 1,
            "environment": "lean@4.36.0",
            "timeout_seconds": 600,
            "proof_file": "Proof.lean",
        }
        command = {
            "adapter": "command",
            "version": 1,
            "environment": "shell@project",
            "timeout_seconds": 30,
        }
        checks = [
            command | {"id": "unit", "argv": ["run", "argv-of-unit"]},
            command
            | {"id": "hidden", "argv": ["sh", "checks/hidden.sh"], "held_out": "heldout/iso-tests"},
            lean | {"id": "proof-build", "adapter": "lean_build"},
            lean
            | {
                "id": "proof-statement",
                "adapter": "lean_challenge",
                "target": "challenges/Reachability.lean",
                "target_sha256": hashlib.sha256(self.files[HELD_OUT]).hexdigest(),
                "held_out": "heldout/lean",
            },
            lean | {"id": "proof-axioms", "adapter": "lean_axioms", "allowed_axioms": ["propext"]},
            lean | {"id": "proof-recheck", "adapter": "lean_recheck"},
        ]
        self.files["run.yaml"] = yaml.safe_dump(run).encode()
        self.files["acceptance.json"] = json.dumps(
            {"schema_version": "1.0", "checks": checks}
        ).encode()
        self.files[SCRIPT] = b"echo the hidden answer\n"


@dataclass
class Served:
    url: str
    idp: FakeIdp
    store: LocalStore
    run_id: str
    revision: str

    def text(self, path: str, accept: str = "application/json") -> str:
        answer = call(
            self.url, self.idp, "GET", f"/runs/{self.run_id}{path}", headers={"Accept": accept}
        )
        assert answer.status_code == 200, answer.text
        return answer.text

    def read(self, path: str) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.text(path))
        return data


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    with FakeIdp() as idp, local_api(tmp_path / "store", idp) as (url, _, store):
        revision = Held().store_in(store)
        run_id = submit_stored(store, revision, "key-1", OWNER, T0).run.run_id
        checks = tuple(record(check_id) for check_id in CHECKS)
        carried = CarriedFrom(
            run_id=EARLIER,
            task_id="api",
            attempt_id="api-1",
            commit="b" * 40,
            base_commit="1" * 40,
            fingerprint="c" * 64,
            check_fingerprints={name: digest(name, "fingerprint") for name in CHECKS},
            checks=checks,
        )
        store.create(
            TaskRecord(
                schema_version="1.0",
                run_id=run_id,
                task_id="api",
                input_revision=revision,
                state=TaskState.RUNNING,
                version=0,
                carried=carried,
                updated_at=T0,
            )
        )
        store.create(
            AttemptRecord(
                schema_version="1.0",
                run_id=run_id,
                task_id="api",
                attempt_id="api-1",
                number=1,
                input_revision=revision,
                state=AttemptState.REJECTED,
                version=0,
                holder="local",
                fencing_token=1,
                base_commit="1" * 40,
                checks=checks,
                updated_at=T0,
            )
        )
        store.save_candidate(
            CandidateRecord(
                schema_version="1.0",
                run_id=run_id,
                base_commit="1" * 40,
                head="1" * 40,
                checks=checks,
            )
        )
        yield Served(url, idp, store, run_id, revision)


def placed(data: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """The check records of each of the three places a report puts them."""
    (task,) = data["tasks"]
    (attempt,) = task["attempts"]
    return [attempt["checks"], data["candidate"]["checks"], task["record"]["carried"]["checks"]]


def assert_withheld(item: dict[str, Any]) -> None:
    assert item["output_withheld"] is True
    for name in BLANKED:
        assert not item.get(name), (item["check_id"], name)
    expected = record(item["check_id"]).model_dump(mode="json")
    assert {name: item[name] for name in KEPT} == {name: expected[name] for name in KEPT}


@pytest.mark.parametrize("path", ["", "/report"])
def test_a_held_out_check_keeps_its_result_and_nothing_of_its_files(
    served: Served, path: str
) -> None:
    text = served.text(path)
    for secret in secrets():
        assert secret not in text, secret
    data = json.loads(text)
    for records in placed(data):
        found = {item["check_id"]: item for item in records}
        for check_id in HELD:
            assert_withheld(found[check_id])
        unit = record("unit").model_dump(mode="json")
        build = record("proof-build").model_dump(mode="json")
        del build["input_digest"]
        assert (found["unit"], found["proof-build"]) == (unit, build)
    carried = data["tasks"][0]["record"]["carried"]
    assert sorted(carried["check_fingerprints"]) == sorted(SHOWN)
    assert "fingerprint" not in carried


def test_the_report_counts_the_held_out_inputs_and_does_not_list_them(served: Served) -> None:
    inputs = served.read("/report")["inputs"]
    assert inputs["held_out_files"] == 2
    listed = {entry["path"] for entry in inputs["files"]}
    assert listed == set(Held().files) - {SCRIPT, HELD_OUT}

    text = served.text("/report", "text/markdown")
    for secret in secrets():
        assert secret not in text, secret
    for path in (SCRIPT, HELD_OUT):
        assert hashlib.sha256(Held().files[path]).hexdigest() not in text
    assert "2 held-out files are not listed." in text
    assert "| `brief.md` |" in text


def test_a_carried_task_downstream_of_a_held_out_check_shows_no_fingerprint() -> None:
    visible = record("unit")
    task = TaskRecord(
        schema_version="1.0",
        run_id=EARLIER,
        task_id="cli",
        input_revision="d" * 64,
        state=TaskState.ACCEPTED,
        version=0,
        carried=CarriedFrom(
            run_id=EARLIER,
            task_id="cli",
            attempt_id="cli-1",
            commit="b" * 40,
            base_commit="1" * 40,
            fingerprint="c" * 64,
            check_fingerprints={"unit": digest("unit", "fingerprint")},
            checks=(visible,),
        ),
        updated_at=T0,
    )
    shown = Withheld(frozenset({"hidden"}), ("heldout",)).task(task)
    assert shown is not None
    assert "fingerprint" not in shown["carried"]
    assert shown["carried"]["check_fingerprints"] == {"unit": digest("unit", "fingerprint")}
    nothing_held = Withheld(frozenset(), ()).task(task)
    assert nothing_held is not None
    assert nothing_held["carried"]["fingerprint"] == "c" * 64


def test_run_detail_and_the_attempt_route_agree_on_every_check(served: Served) -> None:
    opened = served.read("/tasks/api/attempts/1")["attempt"]["checks"]
    (attempt,) = served.read("")["tasks"][0]["attempts"]
    assert [
        {name: value for name, value in item.items() if name != "output_withheld"}
        for item in attempt["checks"]
    ] == opened


def test_a_store_that_cannot_answer_raises_and_withholds_nothing_quietly(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    def away(*_: object) -> Path:
        raise StoreUnavailableError("the store cannot be reached")

    monkeypatch.setattr(served.store, "input_file", away)
    with pytest.raises(StoreUnavailableError):
        build(served.store, served.store, file_evidence(served.store), served.run_id)


def test_the_manifest_is_read_once_however_often_the_run_is_polled(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[str] = []
    held = served.store.input_file

    def counted(revision: str, path: str) -> Path:
        read.append(path)
        return held(revision, path)

    monkeypatch.setattr(served.store, "input_file", counted)
    views = [served.text("") for _ in range(4)]
    served.text("/report")
    assert read == ["acceptance.json"]
    assert len(set(views)) == 1


def test_an_unreadable_acceptance_manifest_withholds_every_check_and_file(served: Served) -> None:
    served.store.input_file(served.revision, "acceptance.json").unlink()
    for path in ("", "/report"):
        data = served.read(path)
        for records in placed(data):
            for item in records:
                assert_withheld(item)
        carried = data["tasks"][0]["record"]["carried"]
        assert carried["check_fingerprints"] == {}
        assert "fingerprint" not in carried
    inputs = served.read("/report")["inputs"]
    assert (inputs["files"], inputs["held_out_files"]) == ([], None)
    text = served.text("/report", "text/markdown")
    assert "The files are not listed, because the acceptance manifest cannot be read." in text
    assert "brief.md" not in text
