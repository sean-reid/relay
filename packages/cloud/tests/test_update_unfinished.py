"""A first install that was cut between a function and its alias, then finished.

`recorded` and the comparison `up` makes must treat a function with no alias as not there yet, and
an owner who does what each screen says must always get to the end: `update` says to run `up`, and
`up` finishes it."""

import json

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, run_with_yes

pytestmark = pytest.mark.tofu

ARGS = ["--profile", "stand-in", "--region", REGION]
UP_ARGS = [*ARGS, "--email", "owner@example.com", "--month-limit-usd", "7"]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")


def functions(moto: Moto) -> dict[str, bool]:
    """Each function there is, and whether it has its live alias."""
    lam = moto.client("lambda")
    found = {}
    for item in lam.list_functions()["Functions"]:
        name = item["FunctionName"]
        aliases = lam.list_aliases(FunctionName=name)["Aliases"]
        found[name] = any(a["Name"] == "live" for a in aliases)
    return found


def test_an_owner_who_does_what_each_screen_says_gets_to_the_end(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.deny("lambda:CreateAlias")
    cut = run_with_yes(sandbox, UP_ARGS)
    assert cut.code == 1, cut.output[-3000:]
    moto.allow("lambda:CreateAlias")
    found = functions(moto)
    assert found, "the cut left no function"
    assert not all(found.values()), found

    mark = len(moto.writes())
    refused = run_with_yes(sandbox, ARGS, command="update")
    assert refused.code == 1, refused.output[-3000:]
    assert "Run `uv run relay-cloud up` to finish it" in refused.output
    assert "Type yes" not in refused.output
    written = moto.writes()[mark:]
    assert written == [], written

    finished = run_with_yes(sandbox, UP_ARGS)
    assert finished.code == 0, finished.output[-4000:]
    assert "Traceback" not in finished.output
    assert all(functions(moto).values()), functions(moto)
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")["Body"]
    assert len(json.loads(body.read())["entries"]) == 2

    done = run_with_yes(sandbox, ARGS, command="update")
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
