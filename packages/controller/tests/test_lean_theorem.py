"""The theorem a challenge names must be one of the targets the verify container finds.

The controller side is the real LeanContainers and the real verdict parser; the verify container
is the real driver run in this process, with only the Lean programs it calls replaced.
"""

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
from lean_driver_support import driver as driver
from lean_fake import GOOD, make_tree, make_trusted
from lean_support import lean

from relay_controller import lean_digest
from relay_controller.container_start import Finished
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_reuse import Earlier, Reuse
from relay_controller.lean_steps import UNKNOWN_THEOREM_CHECK, Plan, shared_steps
from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, CheckOutcome
from relay_domain.fingerprint import check_fingerprints
from relay_domain.tasks import CheckRecord

REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"
IMAGE = "sha256:" + "a" * 64
OLD_IMAGE_VERDICT = GOOD.encode()
GARBLED = b"kind=ok\n"


def definitions(theorem: str | None) -> list[CheckDefinition]:
    extra: dict[str, Any] = {} if theorem is None else {"theorem": theorem}
    return [
        lean("lean_build", 600),
        lean("lean_challenge", 700, **extra),
        lean("lean_axioms", 800, allowed_axioms=["propext"]),
        lean("lean_recheck", 900),
    ]


def plan_for(theorem: str | None) -> Plan:
    found = shared_steps(definitions(theorem))
    assert found is not None
    return found


class DriverSandbox:
    """Runs the verify step by calling the driver's own verify on the mounted files; the build
    step leaves the real export of `Nat.add_comm`. `old` answers as an image without the theorem
    check does: it ignores Theorem.txt and writes the old verdict."""

    def __init__(self, driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.driver = driver
        self.mounted: list[dict[str, Path]] = []
        self.old = False
        self.garbled = False
        self.verdict: str | None = None
        checker = tmp_path / "checker.sh"
        checker.write_text("#!/bin/sh\nexit 0\n")
        checker.chmod(0o755)
        monkeypatch.setattr(driver, "CHECKER", str(checker))
        self.names: list[list[str | int]] = [["Nat", "add_comm"]]

        def export(
            root: Path, module: str, wanted: Any, destination: Path, budget: Any = None
        ) -> bool:
            shutil.copyfile(REAL, destination)
            return True

        monkeypatch.setattr(driver, "_export", export)
        self.tmp_path = tmp_path

    def settings(self) -> dict[str, object]:
        return {"memory": "10g"}

    def image_id(self) -> str | None:
        return IMAGE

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
        log.write_bytes(b"")
        step = argv[3]
        if step == "trust":
            (out / "targets.json").write_text(json.dumps(self.names))
            (out / "oleans").mkdir()
            return Finished(0, False, IMAGE)
        if step == "build":
            shutil.copyfile(REAL, out / "proof.export")
            return Finished(0, False, IMAGE)
        self.mounted.append(dict(files))
        inputs = Path(tempfile.mkdtemp(dir=self.tmp_path))
        for name, path in files.items():
            if path.is_dir():
                shutil.copytree(path, inputs / name)
            elif not (self.old and name == lean_digest.THEOREM):
                shutil.copyfile(path, inputs / name)
        self.driver.IN, self.driver.OUT = inputs, out
        if self.old:
            (out / "verdict.txt").write_bytes(GARBLED if self.garbled else OLD_IMAGE_VERDICT)
            return Finished(0, False, IMAGE)
        status = self.driver.verify(int(argv[4]), argv[5:])
        written = out / "verdict.txt"
        self.verdict = written.read_text() if written.exists() else None
        return Finished(status, False, IMAGE)


@pytest.fixture
def sandbox(driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> DriverSandbox:
    return DriverSandbox(driver, monkeypatch, tmp_path)


def verified(sandbox: DriverSandbox, tmp_path: Path, theorem: str | None) -> Any:
    tmp_path = Path(tempfile.mkdtemp(dir=tmp_path))
    tree, trusted = make_tree(tmp_path), make_trusted(tmp_path)
    checks = definitions(theorem)
    logs = {item.id: tmp_path / f"{item.id}.log" for item in checks}
    found = LeanContainers(sandbox).run(plan_for(theorem), checks, tree, trusted, logs)  # type: ignore[arg-type]
    return found["lean-challenge"], found


def test_a_theorem_that_is_a_target_passes_by_its_full_name(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    _, found = verified(sandbox, tmp_path, "Nat.add_comm")
    assert {item.outcome for item in found.values()} == {CheckOutcome.PASSED}
    assert len(sandbox.mounted) == 1
    assert lean_digest.THEOREM in sandbox.mounted[0]
    assert sandbox.verdict == GOOD + "theorem=Nat.add_comm\n"


def test_a_name_that_is_only_the_last_parts_of_the_target_is_refused_by_the_controller(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    done, _ = verified(sandbox, tmp_path, "add_comm")
    assert sandbox.verdict == GOOD + "theorem=Nat.add_comm\n"
    assert done.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert done.detail == (
        "the verifier found the theorem Nat.add_comm, which is not the one the challenge names"
    )


@pytest.mark.parametrize("theorem", ["Nat.add_assoc", "comm", "Foo.Nat.add_comm", "add"])
def test_a_theorem_that_is_not_a_target_ends_the_check_in_an_environment_error(
    sandbox: DriverSandbox, tmp_path: Path, theorem: str
) -> None:
    done, _ = verified(sandbox, tmp_path, theorem)
    assert done.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert done[1] == 3
    assert sandbox.verdict is None


def test_a_challenge_that_names_no_theorem_is_judged_as_before(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    _, found = verified(sandbox, tmp_path, None)
    assert {item.outcome for item in found.values()} == {CheckOutcome.PASSED}
    assert lean_digest.THEOREM not in sandbox.mounted[0]
    assert sandbox.verdict == GOOD


def test_an_image_that_does_not_know_the_theorem_check_is_not_taken_for_one_that_passed_it(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    sandbox.old = True
    done, _ = verified(sandbox, tmp_path, "Nat.add_assoc")
    assert done.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert done.detail == UNKNOWN_THEOREM_CHECK


def test_a_verdict_that_is_unreadable_for_another_reason_keeps_the_general_line(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    sandbox.old = True
    sandbox.garbled = True
    done, _ = verified(sandbox, tmp_path, "Nat.add_assoc")
    assert done.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert done.detail == "the verifier left no readable result"


def test_a_newer_image_under_a_controller_that_names_no_theorem_still_parses(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    done, _ = verified(sandbox, tmp_path, None)
    assert done.outcome is CheckOutcome.PASSED


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("bar", ["bar"]),
        ("Foo.bar", ["Foo", "bar"]),
        ("«a».c", None),
        ("x'.y_1", ["x'", "y_1"]),
        ("", None),
        (".", None),
        ("a.", None),
        (".a", None),
        ("a..b", None),
        ("«a", None),
    ],
)
def test_a_theorem_name_is_read_the_way_the_source_writes_it(
    driver: Any, text: str, parts: list[str] | None
) -> None:
    assert driver._theorem_parts(text) == parts


@pytest.mark.parametrize(
    ("theorem", "found"),
    [
        ("one", True),
        ("A.one", True),
        ("B.two", True),
        ("two", True),
        ("A.two", False),
        ("ne", False),
        ("C.one", False),
        ("B.B.two", False),
    ],
)
def test_a_theorem_among_several_targets_matches_on_whole_parts_from_the_end(
    driver: Any, theorem: str, found: bool
) -> None:
    (driver.IN / driver.THEOREM).write_text(theorem)
    notes = driver._theorem_note([["A", "one"], ["B", "two"], ["A", "B", "three"]])
    full = {"one": "A.one", "A.one": "A.one", "B.two": "B.two", "two": "B.two"}
    assert notes == ([f"theorem={full[theorem]}"] if found else None)


@pytest.mark.parametrize(
    ("wanted", "names", "line"),
    [
        ("t", [["A", "t"], ["B", "t"]], None),
        ("A.t", [["A", "t"], ["B", "t"]], "theorem=A.t"),
        ("t", [["t"], ["A", "t"]], "theorem=t"),
        ("t", [["A", "t"], ["A", "u"]], "theorem=A.t"),
    ],
)
def test_a_name_that_fits_several_targets_is_taken_only_when_one_is_the_name_whole(
    driver: Any, wanted: str, names: list[list[str]], line: str | None
) -> None:
    (driver.IN / driver.THEOREM).write_text(wanted)
    assert driver._theorem_note(names) == ([line] if line else None)


def test_without_the_file_the_driver_adds_no_line(driver: Any) -> None:
    assert driver._theorem_note([["A", "one"]]) == []


def test_a_file_that_cannot_be_read_is_refused(driver: Any) -> None:
    (driver.IN / driver.THEOREM).write_bytes(b"\xff\xfe")
    assert driver._theorem_note([["A", "one"]]) is None


def digest_of(sandbox: DriverSandbox, tmp_path: Path, theorem: str | None) -> str | None:
    done, _ = verified(sandbox, tmp_path, theorem)
    return str(done.digest) if done.digest is not None else None


def test_the_theorem_is_an_input_of_the_digest(sandbox: DriverSandbox, tmp_path: Path) -> None:
    none = digest_of(sandbox, tmp_path, None)
    one = digest_of(sandbox, tmp_path, "Nat.add_comm")
    other = digest_of(sandbox, tmp_path, "add_comm")
    assert None not in (none, one, other)
    assert len({none, one, other}) == 3


def test_the_digest_asked_for_before_the_run_is_the_one_a_theorem_run_records(
    sandbox: DriverSandbox, tmp_path: Path
) -> None:
    asked: list[str | None] = []

    def decide(digest: str | None) -> None:
        asked.append(digest)

    tree, trusted = make_tree(tmp_path), make_trusted(tmp_path)
    checks = definitions("Nat.add_comm")
    logs = {item.id: tmp_path / f"{item.id}.log" for item in checks}
    found = LeanContainers(sandbox).run(  # type: ignore[arg-type]
        plan_for("Nat.add_comm"), checks, tree, trusted, logs, decide
    )
    (before,) = asked
    assert before is not None
    assert {item.digest for item in found.values()} == {before}


def test_a_result_saved_before_the_theorem_check_does_not_stand(
    sandbox: DriverSandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as earlier:
        earlier.setattr(lean_digest, "FORMAT", 1)
        old = digest_of(sandbox, tmp_path, None)
    checks = definitions(None)
    fingerprints = check_fingerprints(
        AcceptanceManifest(schema_version="1.0", checks=tuple(checks)), []
    )
    records = {
        item.id: CheckRecord(
            check_id=item.id,
            version=item.version,
            adapter=item.adapter,
            outcome=CheckOutcome.PASSED,
            commit="c" * 40,
            exit_status=0,
            detail="",
            input_digest=old,
            fingerprint=fingerprints[item.id],
        )
        for item in checks
    }
    reuse = Reuse(
        {"t": Earlier("attempt", records)}, {item.id: "t" for item in checks}, fingerprints
    )
    asked = reuse.for_group(checks)
    assert asked(old) is not None
    assert asked(digest_of(sandbox, tmp_path, None)) is None
