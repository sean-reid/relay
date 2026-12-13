"""The requirement trace, taken through the real init, prepare, vet and review commands."""

import json
import socket
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main as controller
from relay_domain.vetting import VETTING_FILE
from repo_fixture import Repo

runner = CliRunner()
REQUIREMENTS = [
    {"id": "reads-pairs", "text": "Reads key=value pairs from a file."},
    {"id": "keeps-text", "text": "Existing text helpers keep working."},
]
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "requirements": REQUIREMENTS,
    "tasks": [
        {
            "id": "parser",
            "kind": "code",
            "goal": "Read key=value files.",
            "writable_paths": ["src/**"],
            "checks": ["parser-basic", "parser-edge", "text-guard"],
        }
    ],
    "checks": [
        {
            "id": "parser-basic",
            "argv": ["sh", "tests/check.sh"],
            "timeout_seconds": 30,
            "protected_paths": ["tests/**"],
            "covers": ["reads-pairs"],
        },
        {
            "id": "parser-edge",
            "argv": ["sh", "checks/hidden-edge.sh"],
            "timeout_seconds": 30,
            "held_out": "held-parser",
            "covers": ["reads-pairs"],
        },
        {
            "id": "text-guard",
            "argv": ["test", "-s", "README.md"],
            "timeout_seconds": 30,
            "regression_guard": True,
            "covers": ["keeps-text"],
        },
    ],
}


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def checks(*replacements: dict[str, Any]) -> list[dict[str, Any]]:
    named = {item["id"]: item for item in replacements}
    return [named.get(check["id"], check) for check in SPEC["checks"]]


def build(repo: Repo, tmp_path: Path, plan: dict[str, Any]) -> Path:
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    repo.write("tests/check.sh", "exit 1\n")
    repo.commit("add the check")
    (tmp_path / "spec" / "held-parser" / "checks").mkdir(parents=True)
    (tmp_path / "spec" / "held-parser" / "checks" / "hidden-edge.sh").write_text("exit 1\n")
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nRead pairs.\n")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.write_text(yaml.safe_dump(plan, sort_keys=False))
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root))
    assert code == 0, output
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    return out


def vetted(out: Path, repo: Repo) -> str:
    """Vet, then prepare so the bundle lists the trace, then the review screen."""
    assert controller(["vet", str(out)]) == 0
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    return review(out, repo)


def review(out: Path, repo: Repo) -> str:
    return agentctl("review", str(out), "--repo", str(repo.root))[1]


def traced(out: Path, repo: Repo) -> dict[str, Any]:
    done = agentctl("review", str(out), "--repo", str(repo.root), "--json")
    found: dict[str, Any] = json.loads(done[1])["vetting"]
    return found


def test_a_full_trace_shows_each_requirement_beside_its_checks_and_no_flag(
    repo: Repo, tmp_path: Path
) -> None:
    out = build(repo, tmp_path, SPEC)
    assert "Not vetted" in review(out, repo)
    screen = vetted(out, repo)
    assert "REQUIREMENTS\n  Requirements belong to the whole handoff" in screen
    assert "  task parser\n" in screen
    assert "reads-pairs  parser-basic, parser-edge (held out)" in screen
    assert "keeps-text   text-guard" in screen
    assert "UNTRACED" not in screen
    assert "NOT COVERED" not in screen
    found = traced(out, repo)
    assert found["state"] == "current"
    assert found["flags"] == []
    assert [item["id"] for item in found["tasks"][0]["requirements"]] == [
        "reads-pairs",
        "keeps-text",
    ]


def test_a_requirement_no_check_covers_and_a_check_that_covers_none_are_flagged(
    repo: Repo, tmp_path: Path
) -> None:
    plan = SPEC | {
        "checks": checks(
            {**SPEC["checks"][0], "covers": ["reads-pairs"]},
            {**SPEC["checks"][2], "covers": []},
        )
    }
    out = build(repo, tmp_path, plan)
    screen = vetted(out, repo)
    assert "NOT COVERED requirement keeps-text: Existing text helpers keep working." in screen
    assert "UNTRACED check text-guard covers no requirement" in screen
    found = traced(out, repo)
    assert found["flags"] == [
        "requirement keeps-text has no check that covers it",
        "task parser: check text-guard covers no requirement",
    ]


def test_a_check_covering_an_unknown_requirement_fails_prepare(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path, SPEC)
    path = out / "acceptance.json"
    found = json.loads(path.read_text())
    found["checks"][0]["covers"] = ["reads-pairz"]
    path.write_text(json.dumps(found))
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code != 0
    assert "check parser-basic covers the unknown requirements: reads-pairz" in output


def test_init_refuses_a_check_that_covers_an_unknown_requirement(
    repo: Repo, tmp_path: Path
) -> None:
    plan = SPEC | {"checks": checks({**SPEC["checks"][0], "covers": ["reads-pairz"]})}
    (tmp_path / "spec").mkdir()
    spec = tmp_path / "spec" / "spec.yaml"
    spec.write_text(yaml.safe_dump(plan, sort_keys=False))
    code, output = agentctl(
        "init", str(spec), "--out", str(tmp_path / "out"), "--repo", str(repo.root)
    )
    assert code != 0
    assert "check parser-basic covers the unknown requirement reads-pairz" in output


def test_a_changed_acceptance_file_makes_the_trace_stale(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path, SPEC)
    vetted(out, repo)
    path = out / "acceptance.json"
    found = json.loads(path.read_text())
    found["checks"][2]["covers"] = []
    path.write_text(json.dumps(found))
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    found = traced(out, repo)
    assert found["state"] == "stale"
    assert "acceptance.json sha256" in found["reasons"][0]
    assert "Not vetted; run relay-controller vet again." in review(out, repo)
    assert controller(["vet", str(out)]) == 0
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    found = traced(out, repo)
    assert found["state"] == "current"
    assert [item["id"] for item in found["uncovered"]] == ["keeps-text"]


def test_a_spec_without_requirements_says_so(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bare = [{k: v for k, v in c.items() if k != "covers"} for c in SPEC["checks"]]
    out = build(
        repo, tmp_path, {k: v for k, v in SPEC.items() if k != "requirements"} | {"checks": bare}
    )
    capsys.readouterr()
    screen = vetted(out, repo)
    assert "no requirements listed" in capsys.readouterr().out
    assert "No requirements listed in the spec, so nothing is traced." in screen
    assert "UNTRACED" not in screen


def test_a_changed_requirement_text_makes_the_trace_stale(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path, SPEC)
    vetted(out, repo)
    path = out / "acceptance.json"
    found = json.loads(path.read_text())
    found["requirements"][0]["text"] = "Reads key=value pairs and comments."
    path.write_text(json.dumps(found))
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert traced(out, repo)["state"] == "stale"


def test_the_trace_is_hash_covered_and_review_changes_nothing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, SPEC)
    vetted(out, repo)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("review opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    listed = {entry["path"] for entry in json.loads((out / "bundle.json").read_text())["files"]}
    assert VETTING_FILE in listed
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    review(out, repo)
    traced(out, repo)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
    (out / VETTING_FILE).write_text("{}\n")
    assert "changed since prepare" in review(out, repo) or "not current" in review(out, repo)
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    found = traced(out, repo)
    assert found["state"] == "stale"
    assert found["reasons"][0].startswith(f"{VETTING_FILE}:")


def test_vet_can_be_run_again_before_prepare(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path, SPEC)
    assert controller(["vet", str(out)]) == 0
    assert controller(["vet", str(out)]) == 0


def test_nothing_about_a_held_out_check_but_its_id_reaches_the_trace(
    repo: Repo, tmp_path: Path
) -> None:
    plan = SPEC | {"checks": checks({**SPEC["checks"][1], "covers": []})}
    out = build(repo, tmp_path, plan)
    screen = vetted(out, repo)
    data = agentctl("review", str(out), "--repo", str(repo.root), "--json")[1]
    section = screen[screen.index("REQUIREMENTS") : screen.index("\nTASKS")]
    shown = [
        (out / VETTING_FILE).read_text(),
        section,
        json.dumps(json.loads(data)["vetting"]),
    ]
    assert "UNTRACED check parser-edge (held out) covers no requirement" in section
    for text in shown:
        for secret in (
            "heldout/parser-edge",
            "hidden-edge",
            "checks/hidden-edge.sh",
            "held-parser",
        ):
            assert secret not in text


def test_vet_refuses_a_directory_that_is_not_prepared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert controller(["vet", str(tmp_path)]) == 2
    assert "not a ready handoff" in capsys.readouterr().err
