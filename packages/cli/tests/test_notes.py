"""agentctl notes on the file store, and through a real API over the file store and over DynamoDB."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from idp_fixture import CLIENT_ID, FakeIdp
from local_api import local_api
from test_remote import login, runner
from typer.testing import Result

from api_server import READ_ONLY, access_token, make_app, serve
from relay_cli.main import app
from relay_domain import notes as rules
from relay_domain.notes import NoteKind, NoteOrigin, NoteStatus, OriginKind
from relay_store.backend import Backend, file_backend
from relay_store.notes import NoteRecords

REPO = "octo-org/example"


class Where:
    def __init__(self, flags: list[str], notes: NoteRecords) -> None:
        self.flags = flags
        self.notes = notes

    def run(self, *arguments: str) -> Result:
        return runner.invoke(app, ["notes", *arguments, *self.flags])


def configure(monkeypatch: pytest.MonkeyPatch, idp: FakeIdp, url: str, auth: Path) -> None:
    for name, value in (
        ("RELAY_API_URL", url),
        ("RELAY_AUTH_URL", idp.url),
        ("RELAY_AUTH_ISSUER", idp.issuer),
        ("RELAY_CLI_CLIENT_ID", CLIENT_ID),
    ):
        monkeypatch.setenv(name, value)
    login(idp, auth)


@pytest.fixture(params=["store", "api over files", "api over dynamodb"])
def where(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    auth_directory: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Where]:
    if request.param == "store":
        backend = file_backend(tmp_path / "store")
        yield Where(["--store", str(tmp_path / "store")], backend.notes)
        return
    with FakeIdp() as idp:
        if request.param == "api over files":
            with local_api(tmp_path / "store", idp) as (url, backend, _):
                configure(monkeypatch, idp, url, auth_directory)
                yield Where([], backend.notes)
            return
        cloud: Backend = request.getfixturevalue("cloud")
        with serve(make_app(cloud, idp)) as url:
            configure(monkeypatch, idp, url, auth_directory)
            yield Where([], cloud.notes)


def test_notes_are_added_listed_edited_and_dropped(where: Where) -> None:
    empty = where.run(REPO)
    assert empty.exit_code == 0, empty.output
    assert empty.output == f"{REPO}: 0 notes, 0 active (limit 50), 0 of 2000 brief characters\n"

    added = where.run(REPO, "add", "integration", "tests", "need", "the", "docker", "socket")
    assert added.exit_code == 0, added.output
    (stored,) = where.notes.read(REPO).notes
    assert added.output.splitlines()[0] == f"added {stored.id}"
    assert stored.text == "integration tests need the docker socket"
    assert (stored.kind, stored.status, stored.origin.kind) == (
        NoteKind.INFORM,
        NoteStatus.ACTIVE,
        OriginKind.OWNER,
    )

    listed = where.run(REPO)
    assert listed.output.splitlines()[0] == (
        f"{REPO}: 1 notes, 1 active (limit 50), 40 of 2000 brief characters"
    )
    assert listed.output.splitlines()[1] == (
        f"{stored.id}  active    inform  owner       integration tests need the docker socket"
    )

    edited = where.run(REPO, "edit", stored.id, "tests need docker")
    assert edited.exit_code == 0, edited.output
    assert where.notes.read(REPO).notes[0].text == "tests need docker"

    dropped = where.run(REPO, "drop", stored.id)
    assert dropped.exit_code == 0, dropped.output
    assert where.notes.read(REPO).notes == ()


def test_a_narrow_note_and_json_output(where: Where) -> None:
    assert where.run(REPO, "add", "--narrow", "src/billing/").exit_code == 0
    shown = json.loads(where.run(REPO, "--json").output)
    assert (shown["repository"], shown["version"]) == (REPO, 1)
    assert [(n["kind"], n["text"]) for n in shown["notes"]] == [("narrow", "src/billing/")]
    refused = where.run(REPO, "add", "--narrow", "keep", "out")
    assert refused.exit_code == 1
    assert "one repository-relative path" in refused.output


def test_a_proposed_note_waits_to_be_accepted(where: Where) -> None:
    proposed = where.notes.change(
        REPO,
        lambda held: rules.add(
            held,
            "retry the flaky check once",
            NoteKind.INFORM,
            NoteStatus.PROPOSED,
            NoteOrigin(kind=OriginKind.RUN, run_id="0194f5a0-0000-7000-8000-000000000001"),
            datetime.now(UTC),
        ),
    )[1]
    listed = where.run(REPO).output.splitlines()
    assert listed[0].startswith(f"{REPO}: 1 notes, 0 active")
    assert "proposed  inform  run 0194f5a0-0000-7000-8000-000000000001" in listed[1]
    assert listed[-1] == "1 proposed; none reaches a brief until accepted"
    done = where.run(REPO, "accept", proposed.id)
    assert done.exit_code == 0, done.output
    (note,) = where.notes.read(REPO).notes
    assert note.status is NoteStatus.ACTIVE
    assert note.accepted_by is not None


def test_a_refusal_is_one_line_and_exits_one(where: Where) -> None:
    for number in range(rules.MAX_ACTIVE):
        assert where.run(REPO, "add", f"note {number}").exit_code == 0
    full = where.run(REPO, "add", "one too many")
    assert full.exit_code == 1
    assert "50 active notes already; drop one first" in full.output
    assert len(where.notes.read(REPO).notes) == rules.MAX_ACTIVE

    secret = where.run(REPO, "add", "token ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    assert secret.exit_code == 1
    assert "looks like a credential, starting 'ghp_'" in secret.output
    assert "abcdefghijklmnop" not in secret.output

    unknown = where.run(REPO, "drop", "n-00000000")
    assert unknown.exit_code == 1
    assert f"No note n-00000000 for {REPO}." in unknown.output


def test_a_bad_command_line_is_refused_before_anything_is_stored(where: Where) -> None:
    for arguments in (
        (REPO, "add"),
        (REPO, "edit", "n-00000000"),
        (REPO, "drop"),
        (REPO, "frobnicate"),
        (REPO, "list", "extra"),
        ("octo-org", "list"),
        (REPO, "drop", "n-00000000", "--json"),
    ):
        assert where.run(*arguments).exit_code == 2, arguments
    assert where.notes.read(REPO).version == 0


def test_a_login_the_api_does_not_accept_is_refused_and_stores_nothing(
    tmp_path: Path, auth_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeIdp() as idp, local_api(tmp_path / "store", idp) as (url, backend, _):
        configure(monkeypatch, idp, url, auth_directory)
        login(idp, auth_directory, token="not-a-token")
        result = runner.invoke(app, ["notes", REPO, "add", "x"])
        assert (result.exit_code, "agentctl login" in result.output) == (1, True)
        login(idp, auth_directory, token=access_token(idp, READ_ONLY))
        weak = runner.invoke(app, ["notes", REPO, "add", "x"])
        assert weak.exit_code != 0
        assert backend.notes.read(REPO).version == 0
        assert runner.invoke(app, ["notes", REPO]).exit_code == 0
