"""`down` for a stack's install, refused before it changes anything: no outputs, a wrong account
number, the outputs of another install, and a bucket setting that is missing or different."""

import json

import pytest
from down_world import versions
from finish_world import Applied
from stack_down import PROFILE, down, fresh, marker_of, outputs_of

from stand_in_world import Moto, run_without_terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return fresh(stand_in_server, tmp_path_factory)


def test_nothing_is_emptied_or_written_when_the_run_is_refused(applied: Applied) -> None:
    moto, values = applied.moto, applied.values
    kept = moto.client("s3")
    kept.put_object(Bucket=values["dashboard_bucket"], Key="page.html", Body=b"kept")
    outputs = outputs_of(applied)
    mark = len(moto.writes())

    asked = down(applied)
    assert asked.code == 1, asked.output[-2000:]
    said = " ".join(asked.output.split())
    assert "relay-cloud down --outputs -" in said
    assert "run the apply again until it succeeds" in said
    assert "deletion protection of the table and of the user pool" in said
    assert moto.writes()[mark:] == []

    wrong = run_without_terminal(
        applied.sandbox,
        [*PROFILE, "--confirm-account", "999999999999", *outputs],
        command="down",
    )
    assert wrong.code == 1, wrong.output[-2000:]
    assert "That wasn't the account number, so I changed nothing." in wrong.output
    assert moto.writes()[mark:] == []
    assert marker_of(moto) is None

    other = json.loads(applied.outputs.read_text())
    other["dashboard_distribution_id"] = "EZZZZZZZZZZZZ"
    elsewhere = applied.outputs.with_name("elsewhere.json")
    elsewhere.write_text(json.dumps(other))
    foreign = down(applied, "--outputs", str(elsewhere))
    assert foreign.code == 1, foreign.output[-2000:]
    assert "are from another install" in foreign.output
    assert moto.writes()[mark:] == []

    ssm = moto.client("ssm")
    held = ssm.get_parameter(Name="/relay/config/inputs_bucket")["Parameter"]["Value"]
    try:
        ssm.put_parameter(
            Name="/relay/config/inputs_bucket", Value="relay-inputs-ffffffff", Overwrite=True
        )
        different = down(applied, *outputs)
        ssm.delete_parameter(Name="/relay/config/inputs_bucket")
        missing = down(applied, *outputs)
    finally:
        ssm.put_parameter(
            Name="/relay/config/inputs_bucket", Value=held, Type="String", Overwrite=True
        )
    assert different.code == 1
    assert "says relay-inputs-ffffffff" in different.output
    assert missing.code == 1
    assert "/relay/config/inputs_bucket is not there" in missing.output
    assert marker_of(moto) is None
    assert [c for c in moto.writes()[mark:] if not c["action"].startswith("ssm:")] == []
    assert versions(moto, values["dashboard_bucket"]) > 0
