"""The verify container on export text a hostile compile could have written itself."""

import json
from pathlib import Path
from typing import Any

import pytest
from lean_support import PROOF_FILE, TRUSTED, candidate, fixture_checks

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, shared_steps

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

META = (
    b'{"meta":{"exporter":{"name":"x","version":"1"},"format":{"version":"3.1.0"},'
    b'"lean":{"githash":"a","version":"4"}}}\n'
)

Records = list[dict[str, Any]]


@pytest.fixture(scope="module")
def sandbox(lean_sandboxes: Sandboxes) -> DockerSandbox:
    return lean_sandboxes.get("lean@4.36.0")


@pytest.fixture(scope="module")
def plan() -> Plan:
    found = shared_steps(fixture_checks(theorem=None))
    assert found is not None
    return found


@pytest.fixture(scope="module")
def honest(sandbox: DockerSandbox, plan: Plan, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The export the build container makes of an honest proof."""
    root = tmp_path_factory.mktemp("honest")
    tree = root / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(candidate("honest"), encoding="utf-8")
    export, step = LeanContainers(sandbox).build(plan, tree, TRUSTED, root, root / "build.log")
    assert export is not None, step
    return export


def records_of(path: Path) -> Records:
    return [json.loads(line) for line in path.read_text().splitlines()]


def written(tmp_path: Path, records: Records) -> Path:
    path = tmp_path / "forged.export"
    path.write_text("".join(json.dumps(item) + "\n" for item in records))
    return path


def verified(
    sandbox: DockerSandbox, plan: Plan, tmp_path: Path, export: Path, trusted: Path = TRUSTED
) -> dict[str, str]:
    containers = LeanContainers(sandbox)
    step, verdict = containers.verify(plan, export, trusted, tmp_path, tmp_path / "verify.log")
    assert step.ended.value == "passed", step
    assert verdict is not None
    return verdict


@pytest.mark.lean_mathlib
def test_the_honest_export_passes_every_property(
    sandbox: DockerSandbox, plan: Plan, honest: Path, tmp_path: Path
) -> None:
    verdict = verified(sandbox, plan, tmp_path, honest)
    assert verdict == {
        "export": "ok",
        "kind": "ok",
        "statement": "ok",
        "declarations": "ok",
        "axioms": "ok",
        "kernel": "ok",
    }


@pytest.mark.lean_mathlib
def test_a_proof_term_that_is_ill_typed_is_rejected_by_the_checker(
    sandbox: DockerSandbox, plan: Plan, honest: Path, tmp_path: Path
) -> None:
    forged = records_of(honest)
    for item in forged:
        if "thm" in item and item["thm"]["name"] == _name(forged, "even_add_even"):
            item["thm"]["value"] = item["thm"]["type"]
    verdict = verified(sandbox, plan, tmp_path, written(tmp_path, forged))
    assert verdict["statement"] == "ok"
    assert verdict["kernel"] == "rejected"


@pytest.mark.lean_mathlib
def test_a_redefined_nat_is_a_changed_declaration(
    sandbox: DockerSandbox, plan: Plan, honest: Path, tmp_path: Path
) -> None:
    forged = records_of(honest)
    nat = _name(forged, "Nat")
    for item in forged:
        if "inductive" in item and item["inductive"]["types"][0]["name"] == nat:
            item["inductive"]["types"][0]["numParams"] = 1
    verdict = verified(sandbox, plan, tmp_path, written(tmp_path, forged))
    assert verdict["declarations"] == "changed"


@pytest.mark.lean_mathlib
def test_a_name_table_that_disagrees_with_the_declarations_finds_no_theorem(
    sandbox: DockerSandbox, plan: Plan, honest: Path, tmp_path: Path
) -> None:
    forged = records_of(honest)
    target = _name(forged, "even_add_even")
    for item in forged:
        if item.get("in") == target:
            item["str"]["str"] = "something_else"
    verdict = verified(sandbox, plan, tmp_path, written(tmp_path, forged))
    assert verdict["kind"] == "not_a_theorem"


@pytest.mark.parametrize(
    ("text", "export"),
    [
        (b"this is not an export\n", "malformed"),
        (b"", "malformed"),
        (META + b"[" * 200000 + b"\n", "malformed"),
        (META + b" " * (5 << 20) + b"\n", "line_too_long"),
    ],
)
def test_text_that_is_not_an_export_gets_a_fixed_line_and_the_checker_is_not_run(
    sandbox: DockerSandbox,
    plan: Plan,
    tmp_path: Path,
    text: bytes,
    export: str,
) -> None:
    path = tmp_path / "junk.export"
    path.write_bytes(text)
    trusted = tmp_path / "Trusted.lean"
    trusted.write_text("theorem t : True := by\n  sorry\n", encoding="utf-8")
    assert verified(sandbox, plan, tmp_path, path, trusted) == {"export": export}


def _name(records: Records, text: str) -> int:
    found: dict[int, str] = {0: ""}
    for item in records:
        if "in" in item:
            body = item.get("str") or item["num"]
            part = body["str"] if "str" in item else str(body["i"])
            before = found[body["pre"]]
            found[item["in"]] = f"{before}.{part}" if before else part
    return next(index for index, name in found.items() if name == text)
