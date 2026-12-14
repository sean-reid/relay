from pathlib import Path

import import_reach
from shard_proof import ROOT, collect_real

import ci_changes


def container_tests() -> list[Path]:
    ids = collect_real(["-m", "docker"], [])["all"]
    return sorted({ROOT / nodeid.split("::")[0] for nodeid in ids})


def reached() -> set[str]:
    return {path.relative_to(ROOT).as_posix() for path in import_reach.reach(container_tests())}


def test_the_container_job_collects_tests() -> None:
    assert len(container_tests()) > 50


def test_every_file_a_container_test_reaches_is_under_a_container_prefix() -> None:
    assert sorted(p for p in reached() if not p.startswith(ci_changes.CONTAINER)) == []


def test_a_package_no_container_test_reaches_does_not_start_the_job() -> None:
    used = {p.split("/")[1] for p in reached() if p.startswith("packages/")}
    for package in sorted(ROOT.glob("packages/*/")):
        if package.name not in used:
            assert not ci_changes.needed([f"packages/{package.name}/src/x.py"])["container"]
