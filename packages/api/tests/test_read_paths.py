"""What the read routes answer over a seeded store, pinned by a digest of each response.

The golden file holds the digest of every answer, status included, with ids named by position. It
was recorded on the sources before the read paths were changed. With RELAY_PERF_RECORD set the
answers are added to the file and the test is skipped, so a recording run is never green. With
RELAY_PERF_DUMP set to a directory the normalised answers are written there to diff.
"""

import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from botocore.awsrequest import AWSResponse
from idp_fixture import FakeIdp
from perf_seed import named, normalised, seed
from spend_fixture import evidence, keep

from api_server import access_token, make_app, serve
from records_fixture import damage_run
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

SIZE = 30
MID = SIZE // 2
OTHER_PROJECT = 14
GOLDEN = Path(__file__).parent / "golden_reads.json"
MARKDOWN = {"Accept": "text/markdown"}


def get(
    api: str, idp: FakeIdp, path: str, headers: dict[str, str] | None = None
) -> httpx2.Response:
    sent = {"Authorization": f"Bearer {access_token(idp)}", **(headers or {})}
    return httpx2.get(api + path, headers=sent, timeout=120)


def digest(response: httpx2.Response) -> str:
    if response.headers["content-type"].startswith("application/json"):
        body = normalised(response.text)
    else:
        body = named(response.text)
    return hashlib.sha256(f"{response.status_code}\n{body}".encode()).hexdigest()


def settle(found: dict[str, str], dumps: dict[str, str]) -> None:
    """Record the answers, or compare them with the recorded ones."""
    dump = os.environ.get("RELAY_PERF_DUMP")
    if dump:
        for label, text in dumps.items():
            name = label.replace(" ", "_").replace("/", "-").replace("?", "-")
            (Path(dump) / f"{name}.txt").write_text(text)
    if os.environ.get("RELAY_PERF_RECORD"):
        held = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
        GOLDEN.write_text(json.dumps({**held, **found}, indent=2) + "\n")
        pytest.skip("recorded")
    recorded = json.loads(GOLDEN.read_text())
    assert found == {label: recorded[label] for label in found}


def test_the_routes_answer_as_recorded(cloud: Backend, idp: FakeIdp) -> None:
    with serve(make_app(cloud, idp)) as api:
        ids = seed(cloud, SIZE)
        mid, other = ids[MID], ids[OTHER_PROJECT]
        paths = {
            "GET /runs": "/runs",
            "GET /runs/{id}": f"/runs/{mid}",
            "GET /runs/{other}": f"/runs/{other}",
            "GET /runs/{id}/events": f"/runs/{mid}/events",
            "GET /runs/{id}/report": f"/runs/{mid}/report",
            "GET /runs/{other}/report": f"/runs/{other}/report",
            "GET /runs/{id}/decisions": f"/runs/{mid}/decisions",
            "GET /runs/{other}/decisions": f"/runs/{other}/decisions",
            "GET /runs/{id}/questions": f"/runs/{mid}/questions",
            "GET /questions": "/questions",
            "GET /budget": "/budget",
            "GET /budget?month": "/budget?month=2026-10",
            "GET /decisions": "/decisions?limit=50",
            "GET /worker": "/worker",
            "GET /control": "/control",
        }
        answers = {label: get(api, idp, path) for label, path in paths.items()}
        answers["GET /runs/{id}/report markdown"] = get(api, idp, f"/runs/{mid}/report", MARKDOWN)
        before: str | None = None
        for page in range(1, 6):
            suffix = "" if before is None else f"&before={before}"
            answer = get(api, idp, f"/decisions?limit=10{suffix}")
            answers[f"GET /decisions page {page}"] = answer
            before = answer.json()["next"]
            if before is None:
                break
        assert page >= 3

    for label, answer in answers.items():
        assert answer.status_code == 200, (label, answer.text)
    found = {f"main {label}": digest(answer) for label, answer in answers.items()}
    settle(found, {f"main {label}": answer.text for label, answer in answers.items()})


class Broken:
    """What each way the budget's inputs can be wrong does to GET /budget."""

    @staticmethod
    def missing_run(cloud: Backend, ids: list[str]) -> None:
        item = evidence(str(uuid4()), "rust-implementation", 1, settled="0.01")
        keep(cloud, item)

    @staticmethod
    def damaged_run(cloud: Backend, ids: list[str]) -> None:
        damage_run(cloud.records, ids[0])

    @staticmethod
    def unreadable_object(cloud: Backend, ids: list[str]) -> None:
        target = f"{ids[0]}/evidence/rust-implementation/rust-implementation-1.json"

        def refuse(request: Any, **_: Any) -> AWSResponse | None:
            if request.url.split("?")[0].endswith(target):
                body = b"<Error><Code>InternalError</Code></Error>"
                headers: Any = {"Content-Length": str(len(body))}
                return AWSResponse("http://bucket", 500, headers, _Raw(body))
            return None

        cloud.evidence.client.meta.events.register("before-send.s3.GetObject", refuse)  # type: ignore[attr-defined]


class _Raw:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        yield self.body

    def read(self, *args: Any) -> bytes:
        return self.body


@pytest.mark.parametrize("way", ["missing_run", "damaged_run", "unreadable_object"])
def test_the_budget_fails_as_recorded(cloud: Backend, idp: FakeIdp, way: str) -> None:
    with serve(make_app(cloud, idp)) as api:
        ids = seed(cloud, 2)
        getattr(Broken, way)(cloud, ids)
        answer = get(api, idp, "/budget")
    assert answer.status_code >= 400, answer.text
    settle({f"{way} GET /budget": digest(answer)}, {f"{way} GET /budget": answer.text})
