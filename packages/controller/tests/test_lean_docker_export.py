"""Exports at the size limit through the real Lean image and the four real adapters."""

import hashlib
import os
import re
from pathlib import Path

import pytest
from lean_image import BASE, LEAN, derive, sandboxes
from lean_support import CANDIDATES, PROOF_FILE, TRUSTED, candidate, fixture_checks

from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_steps import MAX_EXPORT_BYTES, MAX_EXPORT_RECORDS
from relay_domain.acceptance import CheckOutcome

pytestmark = [pytest.mark.docker, pytest.mark.lean_image, pytest.mark.lean_mathlib]

SMALL_LIMIT = 4096
SMALL_TAG = f"relay-lean-limit-test:{SMALL_LIMIT}"


def records(
    runner: ContainerRunner,
    tmp_path: Path,
    text: str,
    trusted: Path,
    seconds: int,
    theorem: str = "even_add_even",
) -> list[tuple[CheckOutcome, str, str]]:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(text, encoding="utf-8")
    checks = [
        item.model_copy(
            update={
                "timeout_seconds": seconds,
                **(
                    {"target_sha256": hashlib.sha256(trusted.read_bytes()).hexdigest()}
                    if item.target_sha256
                    else {}
                ),
            }
        )
        for item in fixture_checks(theorem=theorem)
    ]
    held = {"proof-statement": {"trusted/EvenAdd.lean": trusted}}
    found = run_all_checks(checks, tree, "c" * 40, tmp_path / "run", "evidence", runner, held)
    logs = tmp_path / "run" / "evidence"
    return [(r.outcome, r.detail, (logs / f"{r.check_id}.log").read_text()) for r in found]


@pytest.fixture(scope="module")
def full(lean_sandboxes: Sandboxes) -> ContainerRunner:
    lean_sandboxes.ready([LEAN])
    return ContainerRunner(lean_sandboxes)


@pytest.fixture(scope="module")
def small() -> ContainerRunner:
    """The same image whose build step counts an export of a few kilobytes as too large."""
    base = os.environ.get(BASE)
    if base is None:
        pytest.skip(f"needs {BASE} set to a built Lean image tag")
    derive(
        base,
        SMALL_TAG,
        {
            "MAX_FILE_BYTES = exportmodel.MAX_BYTES": f"MAX_FILE_BYTES = {SMALL_LIMIT}",
            "(MAX_FILE_BYTES, MAX_FILE_BYTES)": "(1 << 30, 1 << 30)",
        },
    )
    sandboxes()
    boxes = Sandboxes(build=lambda dockerfile, name, seconds, args: SMALL_TAG)
    boxes.ready([LEAN])
    return ContainerRunner(boxes)


def test_an_export_that_reaches_the_limit_is_reported_as_too_large(
    small: ContainerRunner, tmp_path: Path
) -> None:
    build, challenge, axioms, kernel = records(
        small, tmp_path, candidate("honest"), TRUSTED, seconds=600
    )
    assert build[:2] == (CheckOutcome.PASSED, "")
    assert challenge[0] is CheckOutcome.FAILED
    first, second = challenge[1].splitlines()
    assert first == f"export: too large, the limit is {MAX_EXPORT_BYTES >> 20} MiB"
    assert "lighter lemmas" in second
    assert "export size: " in challenge[2]
    assert axioms[0] is kernel[0] is CheckOutcome.NOT_RUN


def test_a_proof_whose_export_is_over_the_old_limit_is_accepted(
    full: ContainerRunner, tmp_path: Path
) -> None:
    text = (CANDIDATES / "commutator_nilpotent.lean").read_text(encoding="utf-8")
    trusted = CANDIDATES / "commutator_nilpotent_trusted.lean"
    found = records(
        full,
        tmp_path,
        text,
        trusted,
        seconds=3600,
        theorem="isNilpotent_of_mul_sub_mul_eq_self",
    )
    assert [(outcome, detail) for outcome, detail, _ in found] == [(CheckOutcome.PASSED, "")] * 4
    size = re.search(r"relay-time export-candidate .* size (\d+)", found[0][2])
    count = re.search(r"relay-time parse-candidate .* records (\d+)", found[1][2])
    assert size is not None
    assert count is not None
    assert 256 << 20 < int(size.group(1)) < MAX_EXPORT_BYTES
    assert int(count.group(1)) < MAX_EXPORT_RECORDS
