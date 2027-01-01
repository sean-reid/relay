"""An install of this checkout whose state is put back at the addresses the moved blocks leave,
so a plan against the checkout holds the moves and nothing else, whatever resources it adds."""

import json
import re
from typing import Any

import pytest
from old_install import STATE_BUCKET, STATE_KEY, Installed, inventory
from stand_in_state import Standard

from relay_cloud.checkout import find
from stand_in_world import Moto, objects

MODULE = "module.relay"
BLOCK = re.compile(r"moved \{\s*from\s*=\s*(\S+)\s*to\s*=\s*(\S+)\s*\}")
COMMENT = re.compile(r'("(?:[^"\\]|\\.)*")|/\*.*?\*/|(?:#|//)[^\n]*', re.DOTALL)
KEYED = re.compile(r'^(\w+)\.(\w+)\["([^"]+)"\]$')


def pairs() -> dict[tuple[str, str], tuple[str, str, str | None]]:
    return parse((find().root / "infra" / "platform" / "moved.tf").read_text())


def parse(source: str) -> dict[tuple[str, str], tuple[str, str, str | None]]:
    """Each moved block of infra/platform as the new (type, name) and the old type, name and key.
    A block from a keyed address wins over one from an unkeyed address to the same place, wherever
    each sits in the file."""
    text = COMMENT.sub(lambda m: m[1] or "", source)
    found: dict[tuple[str, str], tuple[str, str, str | None]] = {}
    for old, new in BLOCK.findall(text):
        key: str | None = None
        if keyed := KEYED.match(old):
            kind, name, key = keyed[1], keyed[2], keyed[3]
        else:
            kind, name = old.split(".")
        new_kind, new_name = new.removeprefix(f"{MODULE}.").split(".")
        if key is None and found.get((new_kind, new_name), (0, 0, None))[2] is not None:
            continue
        found[(new_kind, new_name)] = (kind, name, key)
    return found


def at_old_addresses(document: dict[str, Any]) -> dict[str, Any]:
    """The state with every resource a moved block names back at its old address."""
    moved = pairs()
    kept: list[dict[str, Any]] = []
    joined: dict[tuple[str, str], dict[str, Any]] = {}
    for resource in document["resources"]:
        found = moved.get((resource["type"], resource["name"]))
        if resource["mode"] != "managed" or resource.get("module") != MODULE or found is None:
            kept.append(resource)
            continue
        kind, name, key = found
        old: dict[str, Any] = {k: v for k, v in resource.items() if k != "module"}
        old["name"] = name
        if key is None:
            kept.append(old)
            continue
        for instance in old["instances"]:
            instance["index_key"] = key
        if (kind, name) in joined:
            joined[(kind, name)]["instances"] += old["instances"]
        else:
            joined[(kind, name)] = old
            kept.append(old)
    names = {f"{MODULE}.{kind}.{name}": f"{old[0]}.{old[1]}" for (kind, name), old in moved.items()}
    for resource in kept:
        resource["dependencies"] = [names.get(d, d) for d in resource.get("dependencies", [])]
        if not resource["dependencies"]:
            resource.pop("dependencies", None)
    return {**document, "resources": kept, "serial": document["serial"] + 1}


def assert_no_changes(output: str) -> None:
    """The output counts no resource to create, update, replace or delete."""
    for kind in ("create", "update", "replace", "delete"):
        assert f"to {kind}" not in output, kind


def modules_of_moved(moto: Moto) -> set[str | None]:
    """Where the resources a moved block names sit now: None for the old addresses."""
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    new = set(pairs())
    old = {(kind, name) for kind, name, _ in pairs().values()}
    return {
        r.get("module")
        for r in json.loads(body)["resources"]
        if r["mode"] == "managed" and (r["type"], r["name"]) in (new | old)
    }


def put_back(installed: Installed) -> None:
    """The state at the old addresses and no lock, so a run moves it again."""
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=STATE_KEY, Body=installed.state.encode())
    s3.delete_object(Bucket=STATE_BUCKET, Key=f"{STATE_KEY}.tflock")
    assert modules_of_moved(installed.moto) == {None}


def install_at_old_addresses(standard: Standard) -> Installed:
    """The shared install of this checkout, with its state moved back to the old addresses."""
    standard.restore()
    moto = standard.moto
    s3 = moto.client("s3")
    body = s3.get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    text = json.dumps(at_old_addresses(json.loads(body)), indent=2)
    s3.put_object(Bucket=STATE_BUCKET, Key=STATE_KEY, Body=text.encode())
    if modules_of_moved(moto) != {None}:
        pytest.fail("the state still holds resources at the new addresses")
    return Installed(moto, standard.sandbox, inventory(moto), objects(moto), text)
