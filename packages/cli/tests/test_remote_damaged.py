"""`relay status` through the API on a run that is damaged."""

from pathlib import Path

import pytest
from idp_fixture import FakeIdp
from local_api import local_api
from test_estimate_advice import through
from typer.testing import CliRunner

from api_server import call
from bundle_fixture import Bundle
from records_fixture import damage_run, damage_task, make_task
from relay_cli.main import app


@pytest.mark.parametrize(
    ("part", "said"),
    [
        ("record", "its saved state cannot be read"),
        ("manifest", "its saved handoff cannot be read; its stored state is queued"),
        ("records", "some of what is saved for it cannot be read; its stored state is queued"),
    ],
)
def test_status_says_a_run_is_damaged_instead_of_failing_on_its_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, idp: FakeIdp, part: str, said: str
) -> None:
    with local_api(tmp_path / "store", idp) as (url, backend, store):
        through(monkeypatch, url, idp)
        content = Bundle().store_in(store)
        made = call(
            url,
            idp,
            "POST",
            "/runs",
            json={"content_sha256": content},
            headers={"Idempotency-Key": "k"},
        )
        run = made.json()["run"]["run_id"]
        if part == "record":
            damage_run(backend.records, run)
        elif part == "records":
            damage_task(backend.records, make_task(backend.records, run))
        else:
            manifest = store._inputs(content) / "manifest.json"
            manifest.chmod(0o644)
            manifest.write_text("{not json")
        result = CliRunner().invoke(app, ["status", run])
    assert (result.exit_code, result.output) == (2, f"run {run} is damaged: {said}\n")
