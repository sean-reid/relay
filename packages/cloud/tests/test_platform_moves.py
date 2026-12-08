"""The files of this checkout, with their moves into the module, plan no difference for what the
files before the move made, with the variable values such an install already has."""

import json
import shutil
from pathlib import Path

import pytest
from platform_world import (
    CASES,
    IGNORED,
    LIFECYCLE,
    MOVED,
    RESOURCE,
    base_files,
    case_is_plain_worker,
    exactly,
    frozen_files,
    holds,
    lay_out,
    moves,
    old_resources,
    pinned,
    runner,
    state_addresses,
    variables,
    with_old_lifecycle_names,
    without_move,
)

from aws_sandbox import Sandbox
from relay_cloud import plans
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import Moto, require_programs

pytestmark = pytest.mark.tofu


@pytest.mark.parametrize("case", list(CASES))
def test_the_files_of_the_move_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox], tmp_path: Path, case: str
) -> None:
    enabled, extra, old_names, oidc = CASES[case]
    require_programs()
    moto, sandbox = world
    stand_in = StandIn(moto.endpoint)
    if oidc:
        moto.client("iam").create_open_id_connect_provider(
            Url="https://token.actions.githubusercontent.com", ClientIDList=["sts.amazonaws.com"]
        )
    root = find()
    old_files = tmp_path / "old-source"
    base_files(root, old_files)
    var_file = variables(tmp_path, enabled, extra)

    shutil.copytree(old_files / "infra" / "platform", tmp_path / "old", ignore=IGNORED)
    old = pinned(tmp_path / "old", stand_in)
    first = runner(old, tmp_path / "old-data", sandbox, stand_in)
    first.init()
    out = tmp_path / "old.tfplan"
    first.plan(var_file, out, lock=True, what="planning the base files")
    first.apply(out, what="applying the base files")
    again = first.plan(var_file, out, lock=True, what="planning the base files")
    before = plans.summarize(again)

    kept = (old / "terraform.tfstate").read_text()
    renamed = {
        f'{LIFECYCLE}.inputs_reports["{key}"]': f"module.relay.{LIFECYCLE}.{key}"
        for key in ("inputs", "reports")
    }

    frozen = frozen_files(root, tmp_path / "frozen", stand_in)
    (frozen / "terraform.tfstate").write_text(kept)
    if old_names:
        with_old_lifecycle_names(frozen / "terraform.tfstate")
    held = state_addresses(frozen / "terraform.tfstate")
    assert len(held) > (60 if enabled else 25)
    expected = {a: renamed.get(a, f"module.relay.{a}") for a in held}
    first_move = runner(frozen, tmp_path / "frozen-data", sandbox, stand_in)
    first_move.init()
    moved = first_move.plan(
        var_file, tmp_path / "frozen.tfplan", lock=True, what="planning the move"
    )
    assert moves(moved) == expected
    exactly(moved, before, case)

    new = lay_out(root, tmp_path / "new", stand_in)
    (new / "terraform.tfstate").write_text(kept)
    if old_names:
        with_old_lifecycle_names(new / "terraform.tfstate")
    second = runner(new, tmp_path / "new-data", sandbox, stand_in)
    second.init()
    saved = tmp_path / "moves.tfplan"
    shown = second.plan(var_file, saved, lock=True, what="planning this checkout")
    assert moves(shown) == expected
    assert plans.summarize(shown).moved == len(held)
    holds(shown, set(expected.values()))

    if case_is_plain_worker(enabled, extra, old_names):
        other = json.loads(var_file.read_text())
        other["broker_artifact"] = {
            "s3_bucket": "somewhere-else",
            "s3_key": "artifacts/relay-broker-other.zip",
            "s3_object_version": "v2",
        }
        var_file.write_text(json.dumps(other))
        shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning again")
        holds(shown, set(expected.values()))
        broker_file = tmp_path / "new" / "relay" / "worker_broker.tf"
        text = broker_file.read_text()
        function = text.index('resource "aws_lambda_function" "broker"')
        ignored = text.index("    ignore_changes", function)
        line_end = text.index("\n", ignored)
        broker_file.write_text(text[:ignored] + "    ignore_changes = []" + text[line_end:])
        shown = second.plan(
            var_file, tmp_path / "mutated.tfplan", lock=True, what="planning once more"
        )
        assert plans.summarize(shown).changes.get("aws_lambda_function.broker[0]") == ("update",)
        broker_file.write_text(text)

    if enabled:
        moved_file = new / "moved.tf"
        kept = moved_file.read_text()
        without_move(new, "aws_sns_topic.owner")
        shown = second.plan(var_file, tmp_path / "lost.tfplan", lock=True, what="planning a loss")
        lost = plans.summarize(shown)
        assert not lost.empty
        assert lost.changes["aws_sns_topic.owner"] == ("delete",)
        assert lost.changes["module.relay.aws_sns_topic.owner"] == ("create",)
        moved_file.write_text(kept)

    second.apply(saved, what="applying the moves")
    shown = second.plan(var_file, tmp_path / "after.tfplan", lock=True, what="planning after")
    holds(shown, set(expected.values()))
    assert plans.summarize(shown).moved == 0
    assert moves(shown) == {}


def test_every_resource_of_the_base_layout_has_a_move_into_the_module(tmp_path: Path) -> None:
    root = find()
    old = old_resources(root, tmp_path)
    assert len(old) > 100
    declared = set(MOVED.findall((root / "infra" / "platform" / "moved.tf").read_text()))
    missing = sorted(
        f"{kind}.{name}"
        for kind, name in old
        if (f"{kind}.{name}", f"module.relay.{kind}.{name}") not in declared
    )
    assert missing == []
    inside: set[str] = set()
    for path in (root / "infra" / "relay").glob("*.tf"):
        inside |= {
            f"module.relay.{kind}.{name}" for kind, name in RESOURCE.findall(path.read_text())
        }
    assert sorted(to for _, to in declared if to not in inside) == []
