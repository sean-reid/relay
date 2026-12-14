"""A spec's source and closes reach run.yaml, survive prepare, and are refused when wrong."""

from pathlib import Path

import pytest
from test_init import manifest_of, origin, run_init, task

from relay_cli.init_spec import HandoffSpec
from relay_cli.prepare import prepare
from relay_domain.manifest import RunManifest
from relay_domain.worksource import MAX_CLOSES
from repo_fixture import Repo

__all__ = ["origin"]

ISSUE = "acme/project#384"


def test_source_and_closes_are_written_and_prepare_keeps_them(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, source=ISSUE, closes=[384, "acme/project#385"])
    assert result.problems == []
    manifest = manifest_of(out)
    assert (manifest.work_source, manifest.closes) == (ISSUE, (384, 385))
    assert manifest.schema_version == "1.2"
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.manifest is not None
    assert (prepared.manifest.work_source, prepared.manifest.closes) == (ISSUE, (384, 385))


def test_a_handoff_without_them_is_byte_identical_to_one_with_empty_values(
    origin: Repo, tmp_path: Path
) -> None:
    none, first = run_init(tmp_path / "none", origin)
    empty, second = run_init(tmp_path / "empty", origin, closes=[])
    assert first.problems == second.problems == []
    assert (none / "run.yaml").read_bytes() == (empty / "run.yaml").read_bytes()
    text = (none / "run.yaml").read_text()
    assert (
        'schema_version: "1.0"' in text
        or "schema_version: '1.0'" in text
        or "schema_version: 1.0" in text
    )
    assert "work_source" not in text
    assert "closes" not in text


def test_the_source_changes_the_content_hash(origin: Repo, tmp_path: Path) -> None:
    plain, _ = run_init(tmp_path / "plain", origin)
    sourced, _ = run_init(tmp_path / "sourced", origin, source=ISSUE)
    hashes = []
    for path in (plain, sourced):
        index = prepare(path, origin.root).index
        assert index is not None
        hashes.append(index.content_sha256)
    assert hashes[0] != hashes[1]


def test_an_issue_of_another_repository_is_refused_with_the_reason(
    origin: Repo, tmp_path: Path
) -> None:
    _, result = run_init(tmp_path, origin, closes=["octo-org/example#7"])
    assert any(
        "closes names octo-org/example#7, but this handoff is for acme/project" in item
        and "only close issues of its own repository" in item
        for item in result.problems
    )


def test_the_repository_of_a_closes_entry_ignores_case(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, closes=["Acme/Project#9"])
    assert result.problems == []
    assert manifest_of(out).closes == (9,)


@pytest.mark.parametrize("entry", ["#12", "12", "acme/project", "acme/project#0"])
def test_a_closes_entry_that_is_not_a_number_or_a_reference_is_refused(
    origin: Repo, tmp_path: Path, entry: str
) -> None:
    _, result = run_init(tmp_path, origin, closes=[entry])
    assert result.problems


def test_the_same_issue_twice_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, closes=[5, "acme/project#5"])
    assert any("closes lists an issue twice" in item for item in result.problems)


@pytest.mark.parametrize(
    "source",
    [
        "see the issue",
        "http://github.com/acme/project/issues/1",
        "acme/project#x",
        "a b.tex#c",
        "x" * 201,
    ],
)
def test_a_source_that_is_not_an_issue_or_a_paper_section_is_refused(source: str) -> None:
    with pytest.raises(ValueError, match="source"):
        HandoffSpec.model_validate({"brief": "b.md", "tasks": [task()], "source": source})


def test_closes_past_the_limit_is_refused() -> None:
    many = list(range(1, MAX_CLOSES + 2))
    with pytest.raises(ValueError, match="at most"):
        HandoffSpec.model_validate({"brief": "b.md", "tasks": [task()], "closes": many})


def test_the_manifest_refuses_a_closed_issue_that_is_not_a_positive_number() -> None:
    fields = {"closes": [0]}
    with pytest.raises(ValueError, match="closes"):
        RunManifest.model_validate(_base() | fields)


def _base() -> dict[str, object]:
    from relay_domain.loading import load_yaml

    fixture = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice" / "run.yaml"
    data = load_yaml(fixture.read_text())
    assert isinstance(data, dict)
    return dict(data)


def test_a_paper_section_of_a_file_at_head_is_accepted(origin: Repo, tmp_path: Path) -> None:
    origin.write("paper/main.tex", "\\section{Intro}\\label{sec:intro}\n")
    origin.commit("add the paper")
    out, result = run_init(tmp_path, origin, source="paper/main.tex#sec:intro")
    assert result.problems == []
    assert manifest_of(out).work_source == "paper/main.tex#sec:intro"


def test_a_paper_file_that_is_not_at_head_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, source="paper/missing.tex#sec:intro")
    assert any(
        "paper/missing.tex, which does not exist at HEAD" in item for item in result.problems
    )


@pytest.mark.parametrize(
    "source",
    ["/etc/paper.tex#sec:a", "../paper.tex#sec:a", "paper/../x.tex#sec:a", "paper//x.tex#sec:a"],
)
def test_a_paper_path_that_leaves_the_repository_or_has_an_empty_segment_is_refused(
    source: str,
) -> None:
    with pytest.raises(ValueError, match="outside the repository or with an empty path segment"):
        HandoffSpec.model_validate({"brief": "b.md", "tasks": [task()], "source": source})


def test_a_hand_edited_closes_is_refused_by_prepare(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, closes=[5])
    assert result.problems == []
    path = out / "run.yaml"
    path.write_text(path.read_text().replace("- 5", "- 5\n- 5"))
    prepared = prepare(out, origin.root)
    assert not prepared.ready
    assert any("closes lists an issue twice" in item for item in prepared.problems)
    path.write_text(
        path.read_text()
        .replace("schema_version: '1.2'", "schema_version: '1.0'")
        .replace('schema_version: "1.2"', 'schema_version: "1.0"')
    )
    assert not prepare(out, origin.root).ready


def test_an_answer_default_wait_is_written_and_prepare_keeps_it(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, answer_default_hours=8)
    assert result.problems == []
    manifest = manifest_of(out)
    assert manifest.execution.answer_default_hours == 8
    assert manifest.schema_version == "1.3"
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.manifest is not None
    assert prepared.manifest.execution.answer_default_hours == 8


def test_a_wait_and_a_source_share_the_newest_version(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, answer_default_hours=2, source=ISSUE, closes=[384])
    assert result.problems == []
    manifest = manifest_of(out)
    assert (manifest.schema_version, manifest.closes) == ("1.3", (384,))


def test_without_a_wait_the_manifest_is_as_it_was(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert "answer_default" not in (out / "run.yaml").read_text()


@pytest.mark.parametrize("hours", [0, 721, "8h"])
def test_a_wait_that_is_not_one_to_720_hours_is_refused(
    origin: Repo, tmp_path: Path, hours: object
) -> None:
    _, result = run_init(tmp_path, origin, answer_default_hours=hours)
    assert any("answer_default_hours" in item for item in result.problems)
