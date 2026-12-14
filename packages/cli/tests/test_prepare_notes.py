"""prepare records a repository's active notes where the run's store is, and review shows them."""

import json
from datetime import UTC, datetime
from pathlib import Path

from test_notes import Where
from test_notes import where as where
from test_remote import runner

from relay_cli.main import app
from relay_domain import notes as rules
from relay_domain.handoff_notes import NOTES_FILE
from relay_domain.notes import NoteOrigin, OriginKind
from repo_fixture import Repo

REPO = "OWNER/REPO"


def prepare(where: Where, handoff: Path, repo: Repo) -> None:
    done = runner.invoke(app, ["prepare", str(handoff), "--repo", str(repo.root), *where.flags])
    assert done.exit_code == 0, done.output


def review(where: Where, handoff: Path, repo: Repo) -> str:
    done = runner.invoke(app, ["review", str(handoff), "--repo", str(repo.root), *where.flags])
    assert "REVIEW" in done.output, done.output
    return done.output


def propose(where: Where, text: str) -> None:
    where.notes.change(
        REPO,
        lambda held: rules.propose(
            held, text, NoteOrigin(kind=OriginKind.PROVE), datetime.now(UTC)
        ),
    )


def test_active_notes_are_recorded_and_review_shows_them(
    where: Where, repo: Repo, handoff: Path
) -> None:
    assert where.run(REPO, "add", "integration", "tests", "need", "docker").exit_code == 0
    assert where.run(REPO, "add", "--narrow", "src/billing/**").exit_code == 0
    propose(where, "retry the flaky check once")

    prepare(where, handoff, repo)

    recorded = json.loads((handoff / NOTES_FILE).read_text())
    assert [(n["kind"], n["text"]) for n in recorded["notes"]] == [
        ("inform", "integration tests need docker"),
        ("narrow", "src/billing/**"),
    ]
    assert recorded["proposed"] == 1
    shown = review(where, handoff, repo)
    assert "\nNOTES\n" in shown
    assert "inform: integration tests need docker" in shown
    assert "narrow: src/billing/**" in shown
    protected = [line for line in shown.splitlines() if line.strip().startswith("protected")]
    assert protected
    assert all("src/billing/**" in line for line in protected)
    assert f"1 proposed note not used; agentctl notes {REPO.casefold()} lists them" in shown


def test_a_repository_with_no_notes_leaves_no_attachment_and_no_block(
    where: Where, repo: Repo, handoff: Path
) -> None:
    prepare(where, handoff, repo)
    assert not (handoff / NOTES_FILE).exists()
    assert "NOTES" not in review(where, handoff, repo)


def test_preparing_again_drops_a_record_the_notes_no_longer_back(
    where: Where, repo: Repo, handoff: Path
) -> None:
    assert where.run(REPO, "add", "integration", "tests", "need", "docker").exit_code == 0
    prepare(where, handoff, repo)
    assert (handoff / NOTES_FILE).is_file()
    (note,) = where.notes.read(REPO).notes
    assert where.run(REPO, "drop", note.id).exit_code == 0
    prepare(where, handoff, repo)
    assert not (handoff / NOTES_FILE).exists()


def test_proposed_notes_alone_show_their_count_and_nothing_else(
    where: Where, repo: Repo, handoff: Path
) -> None:
    propose(where, "retry the flaky check once")
    prepare(where, handoff, repo)
    recorded = json.loads((handoff / NOTES_FILE).read_text())
    assert (recorded["notes"], recorded["proposed"]) == ([], 1)
    assert "1 proposed note not used" in review(where, handoff, repo)
