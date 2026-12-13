"""Which run a --from-run names, and that prepare reads the file store it is given."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.gates import carry_gate
from relay_cli.main import app
from relay_domain.carry import CarriedTask, CarryRecord
from relay_domain.tasks import CarriedFrom, KeptBundle

RUN = "0123abcd-4567-4def-8abc-0123456789ab"


def record() -> CarryRecord:
    origin = CarriedFrom(
        run_id="run-0000",
        task_id="api",
        attempt_id="api-1",
        commit="2" * 40,
        base_commit="1" * 40,
        fingerprint="c" * 64,
        check_fingerprints={},
    )
    return CarryRecord(
        schema_version="1.0",
        from_run=RUN,
        commit="1" * 40,
        acceptance_sha256="a" * 64,
        manifest_sha256="b" * 64,
        carried=(
            CarriedTask(
                id="api",
                source=origin,
                bundle=KeptBundle(name="bundles/api.bundle", size=1, sha256="b" * 64),
            ),
        ),
        open=(),
    )


@pytest.mark.parametrize("named", [RUN, RUN[:8], RUN[:20]])
def test_the_run_or_a_prefix_of_eight_or_more_characters_names_it(named: str) -> None:
    assert carry_gate(record(), named) == []


@pytest.mark.parametrize("named", ["", "0", "0123", RUN[:7], "ffffffff", RUN + "0"])
def test_nothing_else_names_it(named: str) -> None:
    assert "it carries from run" in carry_gate(record(), named)[0]


def test_a_bundle_with_no_carry_record_is_not_the_run_asked_for_and_none_asked_for_passes() -> None:
    assert "it has no carry record" in carry_gate(None, RUN)[0]
    assert carry_gate(None, None) == []
    assert carry_gate(record(), None) == []


def test_prepare_from_a_run_refuses_a_cloud_environment_instead_of_reading_the_local_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path
    (directory / "run.yaml").write_text("x: 1\n")
    monkeypatch.delenv("RELAY_STORE", raising=False)
    monkeypatch.setenv("RELAY_TABLE_NAME", "table")
    done = CliRunner().invoke(
        app, ["prepare", str(directory), "--repo", str(directory), "--from-run", RUN]
    )
    assert done.exit_code == 2
    assert "works on the file store only" in done.output
    assert "pass --store" in done.output
