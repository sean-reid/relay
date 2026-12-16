import json
from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, run_init
from test_init import origin as origin

from relay_cli.init import Initialized
from relay_cli.init_spec import DocumentSpec, TaskSpec
from relay_cli.prepare import prepare
from relay_domain.loading import load_json
from repo_fixture import Repo

QUEUE = "The queue holds at most\nsixty-four entries and drops the oldest.\n"
DOCUMENT = {
    "path": "docs/guide.md",
    "sections": ["Overview", "Install", "Usage"],
    "min_words": 400,
    "max_words": 1200,
}
CLAIMS = {
    "claims": "docs/claims.json",
    "sources": ["src/queue.txt", "lib"],
    "min_claims": 3,
}


def writing_task(name: str = "guide", **fields: Any) -> dict[str, Any]:
    return {
        "id": name,
        "kind": "documentation",
        "goal": "Write the guide to the queue.",
        "document": DOCUMENT | fields.pop("document", {}),
    } | fields


def writing_repo(origin: Repo) -> Repo:
    origin.write("src/queue.txt", QUEUE)
    origin.write("lib/a.txt", "alpha\n")
    if not (origin.root / "docs/claims.json").exists():
        origin.write("docs/claims.json", json.dumps({"claims": []}))
    if origin.git("status", "--porcelain"):
        origin.commit("add sources")
    return origin


def initialized(tmp_path: Path, origin: Repo, **fields: Any) -> tuple[Path, Initialized]:
    return run_init(tmp_path, writing_repo(origin), tasks=[writing_task(**fields)], checks=[])


def acceptance_of(out: Path) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in load_json((out / "acceptance.json").read_text())["checks"]}


def test_a_document_task_gives_the_relay_doc_checks_in_the_generic_environment(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = initialized(tmp_path, origin, document=CLAIMS)
    assert result.problems == []
    base = {"adapter": "command", "version": 1, "environment": "generic@1", "timeout_seconds": 900}
    pins = ["src/queue.txt", "lib/**"]
    path = "docs/guide.md"
    assert load_json((out / "acceptance.json").read_text()) == {
        "schema_version": "1.0",
        "checks": [
            base
            | {
                "id": "guide-sections",
                "argv": [
                    "relay-doc",
                    "sections",
                    path,
                    "--require=Overview",
                    "--require=Install",
                    "--require=Usage",
                    "--order",
                ],
                "protected_paths": pins,
            },
            base
            | {
                "id": "guide-words",
                "argv": ["relay-doc", "words", path, "--min=400", "--max=1200"],
                "protected_paths": pins,
            },
            base
            | {
                "id": "guide-links",
                "argv": ["relay-doc", "links", path],
                "protected_paths": pins,
            },
            base
            | {
                "id": "guide-claims",
                "argv": [
                    "relay-doc",
                    "claims",
                    "docs/claims.json",
                    f"--document={path}",
                    "--min-claims=3",
                    "--source=src/queue.txt",
                    "--source=lib",
                ],
                "protected_paths": pins,
            },
            base
            | {
                "id": "guide-build",
                "argv": ["relay-doc", "build", path, "--to=html"],
                "protected_paths": pins,
            },
        ],
    }
    (made,) = manifest_of(out).tasks
    assert made.environment == "generic@1"
    assert made.writable_paths == (path, "docs/claims.json")
    assert made.route_policy == "grounded-writing@1"
    assert str(made.model_budget_usd) == "1.00"
    assert made.acceptance_checks == tuple(
        f"guide-{n}" for n in ("sections", "words", "links", "claims", "build")
    )
    assert str(manifest_of(out).budget.total_usd) == "3.20"


def test_the_handoff_goes_through_prepare_and_is_ready(origin: Repo, tmp_path: Path) -> None:
    out, result = initialized(tmp_path, origin, document=CLAIMS)
    assert result.problems == []
    prepared = prepare(out, origin.root)
    assert (prepared.problems, prepared.ready) == ([], True)


def test_without_a_claims_map_or_word_bounds_those_checks_are_left_out(
    origin: Repo, tmp_path: Path
) -> None:
    document = {"min_words": None, "max_words": None}
    out, result = initialized(tmp_path, origin, document=document)
    assert result.problems == []
    assert list(acceptance_of(out)) == ["guide-sections", "guide-links", "guide-build"]
    assert manifest_of(out).tasks[0].writable_paths == ("docs/guide.md",)
    assert all("protected_paths" not in c for c in acceptance_of(out).values())
    assert prepare(out, origin.root).ready


def test_a_given_claims_map_is_protected_and_not_the_workers_to_write(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = initialized(tmp_path, origin, document=CLAIMS | {"claims_given": True})
    assert result.problems == []
    assert manifest_of(out).tasks[0].writable_paths == ("docs/guide.md",)
    checks = acceptance_of(out)
    assert checks["guide-claims"]["protected_paths"] == [
        "src/queue.txt",
        "lib/**",
        "docs/claims.json",
    ]
    assert prepare(out, origin.root).ready


def test_stated_writable_paths_replace_the_derived_ones(origin: Repo, tmp_path: Path) -> None:
    out, result = initialized(tmp_path, origin, writable_paths=["docs/**"])
    assert result.problems == []
    assert manifest_of(out).tasks[0].writable_paths == ("docs/**",)


def test_a_timeout_comes_from_check_timeout_seconds(origin: Repo, tmp_path: Path) -> None:
    out, result = initialized(tmp_path, origin, check_timeout_seconds=120)
    assert result.problems == []
    assert {c["timeout_seconds"] for c in acceptance_of(out).values()} == {120}


def refused(tmp_path: Path, origin: Repo, **fields: Any) -> list[str]:
    _, result = initialized(tmp_path, origin, **fields)
    assert not result.written
    return result.problems


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"kind": "code"}, "a document belongs to a documentation task"),
        ({"writable_paths": ["src/**"]}, "writable_paths do not cover docs/guide.md"),
        ({"document": {"path": "docs/guide.txt"}}, "is not a Markdown file"),
        ({"document": {"sections": []}}, "sections"),
        ({"document": {"sections": [" "]}}, "a section title is empty"),
        ({"document": {"min_words": 9, "max_words": 3}}, "min_words is over max_words"),
        ({"document": {"claims": "docs/c.json"}}, "a claims map needs sources"),
        ({"document": {"sources": ["src/queue.txt"]}}, "need a claims map path"),
        ({"document": {"claims": "docs/guide.md", "sources": ["src"]}}, "the same file"),
        ({"document": {"unknown": 1}}, "unknown"),
        ({"id": "x" * 60}, "the id is too long to name its document checks"),
        (
            {"document": CLAIMS, "writable_paths": ["docs/guide.md"]},
            "do not cover docs/claims.json",
        ),
    ],
)
def test_a_spec_that_cannot_be_a_document_task_is_refused(
    origin: Repo, tmp_path: Path, fields: dict[str, Any], reason: str
) -> None:
    assert reason in " ".join(refused(tmp_path, origin, **fields))


def test_a_source_the_commit_lacks_is_refused(origin: Repo, tmp_path: Path) -> None:
    problems = refused(tmp_path, origin, document=CLAIMS | {"sources": ["src/gone.txt"]})
    assert problems == ["task guide: the source src/gone.txt is not in the commit"]


def test_a_given_map_is_read_from_the_commit(origin: Repo, tmp_path: Path) -> None:
    given = CLAIMS | {"claims_given": True}
    assert (
        "is not a regular file at HEAD"
        in refused(tmp_path, origin, document=given | {"claims": "docs/none.json"})[0]
    )
    origin.write("docs/claims.json", "{nope")
    origin.commit("break the map")
    assert "is not a list of claims with sources" in refused(tmp_path, origin, document=given)[0]
    cite = {"claims": [{"passage": "p", "quote": "q", "source": "README.md"}]}
    origin.write("docs/claims.json", json.dumps(cite))
    origin.commit("cite outside the sources")
    assert (
        "cites 'README.md', outside the task's sources"
        in refused(tmp_path, origin, document=given)[0]
    )


def test_a_check_listed_beside_a_document_task_keeps_the_shell_environment(
    origin: Repo, tmp_path: Path
) -> None:
    check = {"id": "extra", "argv": ["true"], "timeout_seconds": 5}
    out, result = run_init(
        tmp_path,
        writing_repo(origin),
        tasks=[writing_task(checks=["extra"])],
        checks=[check],
    )
    assert result.problems == []
    found = acceptance_of(out)
    assert found["extra"]["environment"] == "shell@project"
    assert manifest_of(out).tasks[0].acceptance_checks[0] == "extra"


def test_a_duplicate_derived_id_is_refused(origin: Repo, tmp_path: Path) -> None:
    check = {"id": "guide-links", "argv": ["true"], "timeout_seconds": 5}
    _, result = run_init(tmp_path, writing_repo(origin), tasks=[writing_task()], checks=[check])
    assert "duplicate check id guide-links" in " ".join(result.problems)


def test_the_spec_models_validate_on_their_own() -> None:
    document = DocumentSpec.model_validate({"path": "a.md", "sections": ["A"]})
    assert document.check_names == ("sections", "links", "build")
    task = TaskSpec.model_validate(
        {"id": "t", "kind": "documentation", "goal": "g", "document": document.model_dump()}
    )
    assert task.writable == ("a.md",)
    assert task.check_ids == ("t-sections", "t-links", "t-build")


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"document": {"path": "-guide.md"}}, "begins with '-'"),
        ({"document": CLAIMS | {"claims": "-claims.json"}}, "begins with '-'"),
        (
            {"document": {"path": "docs/guide.md", "claims": "src/m.json", "sources": ["src"]}},
            "the claims map src/m.json lies under the source src",
        ),
        (
            {"document": CLAIMS | {"path": "lib/guide.md"}},
            "the document lib/guide.md lies under the source lib",
        ),
        ({"document": {"sections": [" Install"]}}, "leading or trailing whitespace"),
        ({"document": {"sections": ["Install "]}}, "leading or trailing whitespace"),
        ({"document": {"sections": ["In\tstall"]}}, "control character"),
        ({"document": {"sections": ["In\x1bstall"]}}, "control character"),
    ],
)
def test_a_document_task_whose_checks_could_never_pass_is_refused(
    origin: Repo, tmp_path: Path, fields: dict[str, Any], reason: str
) -> None:
    assert reason in " ".join(refused(tmp_path, origin, **fields))


def test_a_given_map_must_name_the_specs_document(origin: Repo, tmp_path: Path) -> None:
    given = CLAIMS | {"claims_given": True}
    item = {"passage": "p", "quote": "q", "source": "src/queue.txt"}
    origin.write("docs/claims.json", json.dumps({"document": "docs/other.md", "claims": [item]}))
    origin.commit("map for another document")
    problems = refused(tmp_path, origin, document=given)
    assert "names the document 'docs/other.md', not 'docs/guide.md'" in " ".join(problems)
    origin.write("docs/claims.json", json.dumps({"document": "docs/guide.md", "claims": [item]}))
    origin.commit("map for this one")
    _, result = initialized(tmp_path, origin, document=given)
    assert result.problems == []


def test_a_spec_with_no_document_task_reads_no_tree_for_documents(
    origin: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import relay_cli.init_writing as writing

    def fail(repo: Path) -> frozenset[str]:
        raise AssertionError("the tree was read")

    monkeypatch.setattr(writing, "head_paths", fail)
    _, result = run_init(tmp_path, origin)
    assert result.problems == []


def test_writable_paths_beyond_the_document_and_its_map_are_warned_about(
    origin: Repo, tmp_path: Path
) -> None:
    _, result = initialized(
        tmp_path, origin, document=CLAIMS, writable_paths=["docs/**", "docs/guide.md"]
    )
    wide = [w for w in result.warnings if "beyond its document" in w]
    assert wide == [
        "task guide may write docs/** beyond its document and claims map; "
        "a linked file it can write can satisfy an anchor"
    ]
    _, result = initialized(tmp_path, origin, document=CLAIMS)
    assert not [w for w in result.warnings if "beyond its document" in w]


def test_an_existing_document_makes_links_and_build_regression_guards(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = initialized(tmp_path, origin)
    assert result.problems == []
    assert not any("regression_guard" in c for c in acceptance_of(out).values())
    origin.write("docs/guide.md", "# Overview\n")
    origin.commit("start the document")
    out, result = initialized(tmp_path / "again", origin)
    assert result.problems == []
    found = acceptance_of(out)
    guards = {name for name, c in found.items() if c.get("regression_guard")}
    assert guards == {"guide-links", "guide-build"}
    assert prepare(out, origin.root).ready


def test_prepare_does_not_look_for_relay_doc_on_the_host_and_says_what_proving_needs(
    origin: Repo, tmp_path: Path
) -> None:
    check = {"id": "extra", "argv": ["no-such-program-here"], "timeout_seconds": 5}
    both, again = run_init(
        tmp_path / "two",
        writing_repo(origin),
        tasks=[writing_task(checks=["extra"])],
        checks=[check],
    )
    assert again.problems == []
    warnings = prepare(both, origin.root).warnings
    assert [w for w in warnings if "relay-doc" in w and "not on this PATH" in w] == []
    assert [w for w in warnings if "no-such-program-here" in w and "not on this PATH" in w]
    notes = [w for w in warnings if "generic@1" in w]
    assert notes == [
        "relay-controller prove --runner local runs checks on this machine, so proving the "
        "generic@1 checks that way needs relay-doc, with relay_doc_text.py beside it, and pandoc on this PATH"
    ]
