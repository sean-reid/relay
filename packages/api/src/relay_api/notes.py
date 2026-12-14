"""A repository's notes: what the owner keeps for later handoffs. Only the owner reaches these
routes; a note a machine proposes is stored by the controller and accepted here."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError

from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_domain import notes as rules
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_domain.identifiers import Repository
from relay_domain.notes import NoteKind, NoteOrigin, NoteStatus, OriginKind, RepoNotes

router = APIRouter()
_REPOSITORY = TypeAdapter(Repository)
_STATUS = {"unknown_note": 404, "empty_note": 422, "note_too_long": 422}
_CONFLICTS = {"too_many_notes", "too_many_active", "brief_too_long"}


class NewNote(Contract):
    text: str
    kind: NoteKind = NoteKind.INFORM


class EditedNote(Contract):
    text: str


def _name(owner: str, name: str) -> str:
    try:
        return _REPOSITORY.validate_python(f"{owner}/{name}")
    except ValidationError:
        raise ApiError(400, "malformed_request", "The repository is not OWNER/NAME.") from None


def _refused(error: rules.NoteRefusedError) -> ApiError:
    status = 409 if error.code in _CONFLICTS else _STATUS.get(error.code, 422)
    return ApiError(status, error.code, str(error))


def _view(held: RepoNotes) -> dict[str, Any]:
    return {
        **held.model_dump(mode="json"),
        "limits": {
            "max_active": rules.MAX_ACTIVE,
            "max_brief_chars": rules.MAX_BRIEF_CHARS,
            "max_text": rules.MAX_TEXT,
            "max_stored": rules.MAX_STORED,
        },
        "brief_chars": len(rules.brief_text(held.notes)),
    }


def _answer(held: RepoNotes, note: rules.Note, status: int) -> JSONResponse:
    return JSONResponse({**_view(held), "note": note.model_dump(mode="json")}, status)


def _change(stores: Stores, repository: str, edit: Any, status: int) -> JSONResponse:
    try:
        held, note = stores.notes.change(repository, edit)
    except rules.NoteRefusedError as error:
        raise _refused(error) from None
    return _answer(held, note, status)


@router.get("/repos/{owner}/{name}/notes")
def read(owner: str, name: str, stores: Stores, caller: Owner) -> dict[str, Any]:
    return _view(stores.notes.read(_name(owner, name)))


@router.post("/repos/{owner}/{name}/notes")
def add(owner: str, name: str, body: NewNote, stores: Stores, caller: Owner) -> JSONResponse:
    actor = Actor(kind=ActorKind.OWNER, id=caller.subject)
    note_id = rules.new_id()
    return _change(
        stores,
        _name(owner, name),
        lambda held: rules.add(
            held,
            body.text,
            body.kind,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            datetime.now(UTC),
            actor,
            note_id,
        ),
        201,
    )


@router.put("/repos/{owner}/{name}/notes/{note_id}")
def edit(
    owner: str, name: str, note_id: str, body: EditedNote, stores: Stores, caller: Owner
) -> JSONResponse:
    return _change(
        stores,
        _name(owner, name),
        lambda held: rules.edit(held, note_id, body.text, datetime.now(UTC)),
        200,
    )


@router.post("/repos/{owner}/{name}/notes/{note_id}/accept")
def accept(owner: str, name: str, note_id: str, stores: Stores, caller: Owner) -> JSONResponse:
    actor = Actor(kind=ActorKind.OWNER, id=caller.subject)
    return _change(
        stores,
        _name(owner, name),
        lambda held: rules.accept(held, note_id, actor, datetime.now(UTC)),
        200,
    )


@router.delete("/repos/{owner}/{name}/notes/{note_id}")
def drop(owner: str, name: str, note_id: str, stores: Stores, caller: Owner) -> JSONResponse:
    return _change(stores, _name(owner, name), lambda held: rules.drop(held, note_id), 200)
