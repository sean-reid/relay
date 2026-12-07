"""The time bound on a run's checks counts the second run a passing go test may get."""

import json

import pytest
import yaml
from slice_support import SLICE

from relay_controller.evidence import runs
from relay_controller.heartbeat_limits import verification_seconds
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.environments import GO, RUST, SHELL
from relay_domain.manifest import RunManifest

TIMEOUT = 100


def bound(environment: str, *argv: str) -> float:
    manifest = RunManifest.model_validate(yaml.safe_load((SLICE / "run.yaml").read_text()))
    document = json.loads((SLICE / "acceptance.json").read_text())
    acceptance = AcceptanceManifest.model_validate(document)
    checks = tuple(
        item.model_copy(
            update={"environment": environment, "argv": argv, "timeout_seconds": TIMEOUT}
        )
        for item in acceptance.checks
    )
    return verification_seconds(manifest, acceptance.model_copy(update={"checks": checks}))


def count() -> int:
    return len(
        AcceptanceManifest.model_validate_json((SLICE / "acceptance.json").read_text()).checks
    )


def test_a_go_check_that_may_be_repeated_is_counted_twice_in_each_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    plain = bound(GO, "go", "test", "./...")
    verbose = bound(GO, "go", "test", "-v", "./...")
    assert plain - verbose == 2 * count() * TIMEOUT


def test_a_go_check_the_report_cannot_be_read_from_is_counted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    assert bound(GO, "go", "test", "-list", ".") == bound(GO, "go", "test", "-v", "./...")


def test_a_pytest_check_is_counted_twice_unless_an_option_keeps_it_from_a_second_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    once = bound(SHELL, "pytest", "--version")
    assert bound(SHELL, "pytest", "-q") - once == count() * TIMEOUT * 2
    assert bound(SHELL, "python", "-m", "pytest") == bound(SHELL, "pytest")
    assert bound(SHELL, "node", "--test") == once


def test_a_rust_check_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    warned = bound(RUST, "cargo", "test")
    monkeypatch.setenv("RELAY_EVIDENCE", "off")
    assert bound(RUST, "cargo", "test") == warned


def test_nothing_extra_is_counted_when_the_setting_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "off")
    assert bound(GO, "go", "test", "./...") == bound(GO, "go", "test", "-v", "./...")


def test_the_count_comes_from_the_one_function_the_hook_uses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    manifest = AcceptanceManifest.model_validate_json((SLICE / "acceptance.json").read_text())
    check = manifest.checks[0].model_copy(
        update={"environment": GO, "argv": ("go", "test", "./...")}
    )
    assert runs(check) == 2
    assert runs(check.model_copy(update={"argv": ("go", "test", "-v")})) == 1
