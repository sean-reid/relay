"""The notes routes over both stores, through the real app and its guard."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import SUB, FakeIdp
from local_api import local_api

from api_server import READ_ONLY, WRITE_ONLY, access_token, call, make_app, serve
from relay_domain import notes as rules
from relay_domain.notes import MAX_ACTIVE, NoteKind, NoteOrigin, NoteStatus, OriginKind
from relay_store.backend import Backend
from relay_store.dynamo import DynamoRecords
from relay_store.notes import NoteRecords

REPO = "octo-org/example"
PATH = f"/repos/{REPO}/notes"


class Served:
    def __init__(self, url: str, backend: Backend, damage: Callable[[], None]) -> None:
        self.url = url
        self.notes: NoteRecords = backend.notes
        self.damage = damage


def _damage_file(root: Path) -> Callable[[], None]:
    path = root / "repos" / "octo-org__example" / "notes.json"

    def damage() -> None:
        path.write_text("{not json")

    return damage


def _damage_table(cloud: Backend) -> Callable[[], None]:
    records = cloud.records
    assert isinstance(records, DynamoRecords)

    def damage() -> None:
        item = records._get(f"REPO#{REPO}", "NOTES", 1e12)
        assert item is not None
        item["record"] = {"S": "{not json"}
        records.client.put_item(TableName=records.table_name, Item=item)

    return damage


@pytest.fixture(params=["file", "dynamodb"])
def served(request: pytest.FixtureRequest, idp: FakeIdp, tmp_path: Path) -> Iterator[Served]:
    if request.param == "file":
        with local_api(tmp_path / "store", idp) as (url, backend, _):
            yield Served(url, backend, _damage_file(tmp_path / "store"))
        return
    cloud: Backend = request.getfixturevalue("cloud")
    with serve(make_app(cloud, idp)) as url:
        yield Served(url, cloud, _damage_table(cloud))


def send(served: Served, idp: FakeIdp, method: str, path: str = PATH, **options: Any) -> Any:
    return call(served.url, idp, method, path, **options)


def code(response: Any, status: int) -> str:
    assert response.status_code == status, response.text
    return str(response.json()["error"]["code"])


def test_a_repository_with_no_notes_reads_empty_with_the_limits(
    served: Served, idp: FakeIdp
) -> None:
    body = send(served, idp, "GET").json()
    assert (body["repository"], body["version"], body["notes"]) == (REPO, 0, [])
    assert body["limits"] == {
        "max_active": 50,
        "max_brief_chars": 2000,
        "max_text": 300,
        "max_stored": 200,
    }
    assert body["brief_chars"] == 0


def test_an_added_note_is_active_and_owner_made_and_is_what_the_store_holds(
    served: Served, idp: FakeIdp
) -> None:
    made = send(served, idp, "POST", json={"text": "integration tests need the docker socket"})
    assert made.status_code == 201, made.text
    note = made.json()["note"]
    assert (note["kind"], note["status"], note["origin"]["kind"]) == ("inform", "active", "owner")
    assert note["accepted_by"] == {"kind": "owner", "id": SUB}
    (stored,) = served.notes.read(REPO).notes
    assert stored.model_dump(mode="json") == note
    listed = send(served, idp, "GET").json()
    assert listed["notes"] == [note]
    assert listed["brief_chars"] == len(note["text"])


def test_a_narrow_note_names_a_path_and_stays_out_of_the_brief(
    served: Served, idp: FakeIdp
) -> None:
    made = send(served, idp, "POST", json={"text": "src/billing/", "kind": "narrow"})
    assert made.status_code == 201, made.text
    assert made.json()["brief_chars"] == 0
    refused = send(served, idp, "POST", json={"text": "keep out of billing", "kind": "narrow"})
    assert code(refused, 422) == "note_not_a_path"


def test_edit_changes_the_text_and_drop_removes_the_note(served: Served, idp: FakeIdp) -> None:
    note = send(served, idp, "POST", json={"text": "one"}).json()["note"]
    edited = send(served, idp, "PUT", f"{PATH}/{note['id']}", json={"text": "two"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["note"]["text"] == "two"
    assert served.notes.read(REPO).notes[0].text == "two"
    dropped = send(served, idp, "DELETE", f"{PATH}/{note['id']}")
    assert dropped.status_code == 200, dropped.text
    assert served.notes.read(REPO).notes == ()
    assert code(send(served, idp, "DELETE", f"{PATH}/{note['id']}"), 404) == "unknown_note"
    assert code(send(served, idp, "PUT", f"{PATH}/n-00000000", json={"text": "x"}), 404) == (
        "unknown_note"
    )


def test_accepting_a_proposed_note_makes_it_active_and_records_who(
    served: Served, idp: FakeIdp
) -> None:
    proposed = served.notes.change(
        REPO,
        lambda held: rules.add(
            held,
            "retry the flaky check once",
            NoteKind.INFORM,
            NoteStatus.PROPOSED,
            NoteOrigin(kind=OriginKind.PROVE),
            datetime.now(UTC),
        ),
    )[1]
    assert send(served, idp, "GET").json()["brief_chars"] == 0
    accepted = send(served, idp, "POST", f"{PATH}/{proposed.id}/accept")
    assert accepted.status_code == 200, accepted.text
    note = accepted.json()["note"]
    assert (note["status"], note["accepted_by"]) == ("active", {"kind": "owner", "id": SUB})
    assert note["origin"] == {"kind": "prove", "run_id": None}
    assert send(served, idp, "GET").json()["brief_chars"] == len("retry the flaky check once")


def test_the_caps_refuse_the_write_with_a_conflict_and_say_what_to_drop(
    served: Served, idp: FakeIdp
) -> None:
    for number in range(MAX_ACTIVE):
        assert send(served, idp, "POST", json={"text": f"note {number}"}).status_code == 201
    refused = send(served, idp, "POST", json={"text": "one too many"})
    assert code(refused, 409) == "too_many_active"
    assert "drop one first" in refused.json()["error"]["message"]
    assert len(served.notes.read(REPO).notes) == MAX_ACTIVE


def test_brief_text_over_two_thousand_characters_is_refused(served: Served, idp: FakeIdp) -> None:
    for _ in range(6):
        assert send(served, idp, "POST", json={"text": "x" * 300}).status_code == 201
    refused = send(served, idp, "POST", json={"text": "y" * 300})
    assert code(refused, 409) == "brief_too_long"
    assert len(served.notes.read(REPO).notes) == 6


def test_text_that_looks_like_a_credential_is_refused_and_not_stored(
    served: Served, idp: FakeIdp
) -> None:
    refused = send(
        served, idp, "POST", json={"text": "deploy with ghp_abcdefghijklmnopqrstuvwxyz0123456789"}
    )
    assert code(refused, 422) == "note_has_credential"
    assert "ghp_" in refused.json()["error"]["message"]
    assert "abcdefghijklmnop" not in refused.text
    assert served.notes.read(REPO).notes == ()


def test_a_bad_body_or_repository_is_malformed(served: Served, idp: FakeIdp) -> None:
    assert code(send(served, idp, "POST", json={"text": "x", "kind": "decide"}), 400) == (
        "malformed_request"
    )
    assert code(send(served, idp, "POST", json={"text": "x", "origin": "run"}), 400) == (
        "malformed_request"
    )
    assert code(send(served, idp, "GET", "/repos/octo-org/example.git/notes"), 400) == (
        "malformed_request"
    )
    assert code(send(served, idp, "POST", json={"text": "  "}), 422) == "empty_note"


def test_every_route_needs_a_login_and_writes_need_the_write_scope(
    served: Served, idp: FakeIdp
) -> None:
    note = send(served, idp, "POST", json={"text": "one"}).json()["note"]
    routes = (
        ("GET", PATH, None),
        ("POST", PATH, {"text": "x"}),
        ("PUT", f"{PATH}/{note['id']}", {"text": "x"}),
        ("POST", f"{PATH}/{note['id']}/accept", None),
        ("DELETE", f"{PATH}/{note['id']}", None),
    )
    for method, path, body in routes:
        bad = send(served, idp, method, path, token="not-a-token", json=body)
        assert code(bad, 401), (method, path)
        if method != "GET":
            weak = send(served, idp, method, path, token=access_token(idp, READ_ONLY), json=body)
            assert weak.status_code == 403, (method, path, weak.text)
    read_only = send(served, idp, "GET", token=access_token(idp, READ_ONLY))
    assert read_only.status_code == 200
    assert send(served, idp, "GET", token=access_token(idp, WRITE_ONLY)).status_code == 403
    assert served.notes.read(REPO).notes[0].text == "one"


def test_a_damaged_record_is_reported_and_left_alone(served: Served, idp: FakeIdp) -> None:
    send(served, idp, "POST", json={"text": "one"})
    served.damage()
    assert code(send(served, idp, "GET"), 409) == "damaged_notes"
    assert code(send(served, idp, "POST", json={"text": "two"}), 409) == "damaged_notes"


def test_an_edit_that_adds_a_credential_is_refused_and_the_note_stays(
    served: Served, idp: FakeIdp
) -> None:
    note = send(served, idp, "POST", json={"text": "one"}).json()["note"]
    edit = {"text": "use ghp_abcdefghijklmnopqrstuvwxyz0123456789"}
    refused = send(served, idp, "PUT", f"{PATH}/{note['id']}", json=edit)
    assert code(refused, 422) == "note_has_credential"
    assert served.notes.read(REPO).notes[0].text == "one"


def test_accepting_a_note_at_the_cap_is_refused_and_it_stays_proposed(
    served: Served, idp: FakeIdp
) -> None:
    for number in range(MAX_ACTIVE):
        send(served, idp, "POST", json={"text": f"note {number}"})
    waiting = served.notes.change(
        REPO,
        lambda held: rules.add(
            held,
            "waiting",
            NoteKind.INFORM,
            NoteStatus.PROPOSED,
            NoteOrigin(kind=OriginKind.PROVE),
            datetime.now(UTC),
        ),
    )[1]
    refused = send(served, idp, "POST", f"{PATH}/{waiting.id}/accept")
    assert code(refused, 409) == "too_many_active"
    assert served.notes.read(REPO).notes[-1].status is NoteStatus.PROPOSED


def test_a_repository_in_another_case_is_the_same_record(served: Served, idp: FakeIdp) -> None:
    assert (
        send(served, idp, "POST", "/repos/Octo-Org/Example/notes", json={"text": "one"}).status_code
        == 201
    )
    assert [n["text"] for n in send(served, idp, "GET").json()["notes"]] == ["one"]
