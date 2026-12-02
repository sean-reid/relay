import hashlib
import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boto3
import httpx2
import pytest
from botocore.stub import Stubber
from idp_fixture import FakeIdp
from local_api import counting, local_api

from api_server import call
from bundle_fixture import Bundle
from fake_jev import FakeJev, Reply
from relay_api.advice import KEY_PARAMETER, REPOSITORIES, Advisor, KeySource, make_advisor
from relay_domain.advice import AdviceRecord, NoAdvice, Unasked
from relay_domain.routes import CODE_TIERS
from relay_routing.jev import input_cost_nanos
from relay_routing.wording import WORDING_VERSION
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore

KEY = "tsk-live-0123456789-SECRET"
PARAMETER = "/relay/secrets/typesafe-api-key"
ASK_SECONDS = 3.0
SLOW_ASK_SECONDS = 0.6


@pytest.fixture
def jev() -> Iterator[FakeJev]:
    fake = FakeJev()
    fake.start()
    yield fake
    fake.stop()


def ssm(*replies: str | None) -> tuple[Any, Stubber]:
    """A real SSM client whose replies are scripted; None is a refused read."""
    client = boto3.client(
        "ssm", region_name="us-east-1", aws_access_key_id="id", aws_secret_access_key="secret"
    )
    stubber = Stubber(client)
    expected = {"Name": PARAMETER, "WithDecryption": True}
    for value in replies:
        if value is None:
            stubber.add_client_error(
                "get_parameter", "AccessDeniedException", expected_params=expected
            )
        else:
            stubber.add_response("get_parameter", {"Parameter": {"Value": value}}, expected)
    stubber.activate()
    return client, stubber


def advisor(
    jev: FakeJev,
    client: Any = None,
    repositories: tuple[str, ...] = ("owner/repo",),
    seconds: float = ASK_SECONDS,
) -> Advisor:
    key = None if client is None else KeySource(PARAMETER, client)
    return Advisor(frozenset(repositories), key, base_url=jev.url, ask_seconds=seconds)


def post_run(api: str, idp: FakeIdp, sha: str, key: str = "k") -> httpx2.Response:
    return call(
        api, idp, "POST", "/runs", json={"content_sha256": sha}, headers={"Idempotency-Key": key}
    )


def stored(store: LocalStore, response: httpx2.Response) -> AdviceRecord:
    held = store.advice(response.json()["run"]["run_id"])
    assert held is not None
    return held


def assert_a_normal_submit(response: httpx2.Response, store: LocalStore) -> None:
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"run", "created"}
    assert body["created"] is True
    assert body["run"]["state"] == "queued"
    assert store.run(body["run"]["run_id"]).model_dump(mode="json") == body["run"]


def test_a_listed_repository_is_asked_once_and_the_advice_is_stored(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, stubber = ssm(KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        sha = bundle.store_in(store)
        before = datetime.now(UTC)
        response = post_run(api, idp, sha)
        assert_a_normal_submit(response, store)
    stubber.assert_no_pending_responses()
    assert len(jev.requests) == 1
    sent = jev.requests[0]
    assert sent["headers"]["Authorization"] == f"Bearer {KEY}"
    tasks = ["rust-implementation", "lean-proof"]
    assert list(sent["body"]["questions"]) == [
        f"{task}/{tier.policy}" for task in tasks for tier in CODE_TIERS
    ]
    held = stored(store, response)
    assert held.reason is None
    assert held.brief_cut is False
    assert [(u.task_id, u.why) for u in held.unasked] == [("documentation", Unasked.DOCUMENTATION)]
    assert (held.model, held.wording_version) == ("jev-1.14.0", WORDING_VERSION)
    assert before <= held.asked_at <= datetime.now(UTC)
    assert [(e.task_id, e.policy) for e in held.estimates] == [
        (task, tier.policy) for task in tasks for tier in CODE_TIERS
    ]
    assert {e.probability for e in held.estimates} == {0.8}
    assert held.usage is not None
    assert (held.usage.input_tokens, held.usage.output_tokens) == (510, 7)
    assert held.usage.cost_nanos == input_cost_nanos(510)
    assert held.usage.attempts == 1
    assert 0 <= held.usage.latency_seconds < ASK_SECONDS


def test_only_the_brief_and_the_task_fields_are_sent(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    source = b"// SOURCE-MARKER\nfn secret() {}\n"
    bundle.files["attachments/lib.rs"] = source
    entry = {
        "path": "attachments/lib.rs",
        "sha256": hashlib.sha256(source).hexdigest(),
        "note": "CONTEXT-MARKER",
    }
    bundle.files["context.json"] = json.dumps(
        {"schema_version": "1.0", "tasks": {"documentation": [entry]}}
    ).encode()
    bundle.files["decisions.jsonl"] += (
        b'{"id": "d2", "summary": "DECISION-MARKER", "status": "decided"}\n'
    )
    client, _ = ssm(KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        assert_a_normal_submit(post_run(api, idp, bundle.store_in(store)), store)
    assert len(jev.requests) == 1
    wire = json.dumps(jev.requests[0]["body"]).encode()
    state = jev.requests[0]["body"]["state"]
    assert "Implement the reachability API." in state
    for path, content in bundle.files.items():
        if path not in ("brief.md", "run.yaml"):
            assert content not in wire, path
            assert json.dumps(content.decode(errors="replace")).encode()[1:-1] not in wire, path
    for marker in (b"DECISION-MARKER", b"CONTEXT-MARKER", b"SOURCE-MARKER", b"cargo", b"sorry"):
        assert marker not in wire


def test_an_unlisted_repository_makes_no_request_and_stores_the_reason(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, stubber = ssm(KEY)
    unlisted = advisor(jev, client, repositories=("someone/else",))
    with local_api(tmp_path / "store", idp, advisor=unlisted) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        held = stored(store, response)
    assert jev.requests == []
    assert jev.accepted == 0
    with pytest.raises(AssertionError):
        stubber.assert_no_pending_responses()
    assert (held.reason, held.model, held.estimates, held.usage) == (
        NoAdvice.NOT_LISTED,
        None,
        (),
        None,
    )


@pytest.mark.parametrize("replies", [(), (None,)], ids=["no parameter named", "read refused"])
def test_no_key_stores_the_reason_and_asks_nothing(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev, replies: tuple[None, ...]
) -> None:
    client = ssm(*replies)[0] if replies else None
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.NO_KEY
    assert jev.requests == []


def test_a_key_is_read_once_and_a_failed_read_is_tried_again_on_the_next_submit(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, stubber = ssm(None, KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        sha = bundle.store_in(store)
        first = post_run(api, idp, sha, "one")
        other = Bundle()
        other.files["brief.md"] = b"# Goal\n\nSomething else.\n"
        second = post_run(api, idp, other.store_in(store), "two")
        third_bundle = Bundle()
        third_bundle.files["brief.md"] = b"# Goal\n\nA third thing.\n"
        third = post_run(api, idp, third_bundle.store_in(store), "three")
        reasons = [stored(store, r).reason for r in (first, second, third)]
    stubber.assert_no_pending_responses()
    assert reasons == [NoAdvice.NO_KEY, None, None]
    assert len(jev.requests) == 2


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ([Reply(status=500)] * 4, NoAdvice.UNAVAILABLE),
        ([Reply(status=403)], NoAdvice.REFUSED),
        ([Reply(status=422)], NoAdvice.REFUSED),
        ([Reply(body=b"not json")], NoAdvice.UNUSABLE),
    ],
    ids=["5xx", "403", "422", "garbage"],
)
def test_a_failing_service_stores_its_reason_and_the_submit_answers_as_before(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    script: list[Reply],
    reason: NoAdvice,
) -> None:
    jev.script(*script)
    client, _ = ssm(KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        started = time.monotonic()
        response = post_run(api, idp, bundle.store_in(store))
        elapsed = time.monotonic() - started
        assert_a_normal_submit(response, store)
        held = stored(store, response)
    assert held.reason is reason
    assert held.estimates == ()
    assert held.usage is None
    assert elapsed < ASK_SECONDS + 2


def test_a_service_slower_than_the_client_deadline_is_unavailable_within_the_bound(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    jev.script(Reply(stall_seconds=30), Reply(stall_seconds=30))
    client, _ = ssm(KEY)
    slow = advisor(jev, client, seconds=SLOW_ASK_SECONDS)
    with local_api(tmp_path / "store", idp, advisor=slow) as (api, _, store):
        started = time.monotonic()
        response = post_run(api, idp, bundle.store_in(store))
        elapsed = time.monotonic() - started
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.UNAVAILABLE
    assert elapsed < SLOW_ASK_SECONDS + 1.5
    assert len(jev.requests) == 1


class SlowSsm:
    def __init__(self, inner: Any, seconds: float) -> None:
        self._inner, self._seconds = inner, seconds

    def get_parameter(self, **request: Any) -> Any:
        time.sleep(self._seconds)
        return self._inner.get_parameter(**request)


def test_a_read_slower_than_the_deadline_stores_the_deadline_within_the_bound(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    slow = advisor(jev, SlowSsm(client, 2.0), seconds=SLOW_ASK_SECONDS)
    with local_api(tmp_path / "store", idp, advisor=slow) as (api, _, store):
        started = time.monotonic()
        response = post_run(api, idp, bundle.store_in(store))
        elapsed = time.monotonic() - started
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.DEADLINE
    assert SLOW_ASK_SECONDS <= elapsed < SLOW_ASK_SECONDS + 1.5
    assert jev.requests == []


def test_a_replay_asks_nothing_more_and_keeps_the_first_advice(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY, KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        sha = bundle.store_in(store)
        first = post_run(api, idp, sha)
        held = stored(store, first)
        again = post_run(api, idp, sha)
        assert (again.status_code, again.json()["created"]) == (200, False)
        assert again.json()["run"] == first.json()["run"]
        assert stored(store, first) == held
    assert len(jev.requests) == 1


def test_a_store_that_cannot_keep_the_advice_does_not_fail_the_submit(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = ssm(KEY)
    nudge, calls = counting()

    def refuse(advice: AdviceRecord) -> bool:
        raise StoreUnavailableError(f"the table is gone, key {KEY}")

    with local_api(tmp_path / "store", idp, nudge, advisor(jev, client)) as (api, _, store):
        monkeypatch.setattr(store, "save_advice", refuse)
        caplog.set_level(logging.DEBUG)
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert store.advice(response.json()["run"]["run_id"]) is None
    assert calls == [1]
    assert "could not store routing advice" in caplog.text
    assert KEY not in caplog.text


def test_the_worker_is_nudged_before_the_advice_is_asked(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    seen: list[tuple[int, AdviceRecord | None]] = []
    stores: list[LocalStore] = []

    def nudge() -> None:
        seen.append((len(jev.requests), stores[0].advice(stores[0].runs().runs[0].run_id)))

    with local_api(tmp_path / "store", idp, nudge, advisor(jev, client)) as (api, _, store):
        stores.append(store)
        response = post_run(api, idp, bundle.store_in(store))
        assert stored(store, response).reason is None
    assert seen == [(0, None)]


class Exploding(Advisor):
    def advise(self, run_id: str, repository: str, load: Any) -> AdviceRecord:
        raise RuntimeError("the advice path broke")


def test_an_advice_path_that_raises_cannot_keep_the_nudge_or_fail_the_submit(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    nudge, calls = counting()
    with local_api(tmp_path / "store", idp, nudge, Exploding(frozenset(), None)) as (api, _, store):
        assert_a_normal_submit(post_run(api, idp, bundle.store_in(store)), store)
    assert calls == [1]


def test_a_nudge_that_has_fired_stays_fired_when_the_service_is_slow(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    jev.script(Reply(stall_seconds=30))
    client, _ = ssm(KEY)
    nudge, calls = counting()
    slow = advisor(jev, client, seconds=SLOW_ASK_SECONDS)
    with local_api(tmp_path / "store", idp, nudge, slow) as (api, _, store):
        assert_a_normal_submit(post_run(api, idp, bundle.store_in(store)), store)
    assert calls == [1]


def test_a_request_with_too_little_budget_left_asks_and_stores_nothing(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    nudge, calls = counting()
    with local_api(tmp_path / "store", idp, nudge, advisor(jev, client), request_seconds=5.0) as (
        api,
        _,
        store,
    ):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert store.advice(response.json()["run"]["run_id"]) is None
    assert jev.requests == []
    assert calls == [1]


def test_the_key_is_in_no_log_record_reply_or_stored_advice(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = ssm(KEY)
    jev.script(Reply(status=403), Reply(status=500), Reply(status=500))
    texts: list[str] = []
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        for name in ("one", "two", "three"):
            other = Bundle()
            other.files["brief.md"] = f"# Goal\n\n{name}\n".encode()
            response = post_run(api, idp, other.store_in(store), name)
            texts.append(response.text)
            texts.append(stored(store, response).model_dump_json())
        runs = store.runs().runs
        texts.extend(
            (store.root / "runs" / run.run_id / "advice.json").read_text("utf-8") for run in runs
        )
    assert any("Bearer" in str(request["headers"]) for request in jev.requests)
    for text in (*texts, caplog.text, repr(advisor(jev, client))):
        assert KEY not in text
    assert "SECRET" not in caplog.text


def test_without_an_advisor_nothing_is_asked_or_stored(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert store.advice(response.json()["run"]["run_id"]) is None
    assert jev.requests == []


def test_the_environment_names_the_list_and_the_parameter() -> None:
    environ = {
        REPOSITORIES: " Sean-Reid/relay-demo , sean-reid/relay-demo-lean,,",
        KEY_PARAMETER: PARAMETER,
    }
    configured = make_advisor(environ, client=object())
    assert configured._repositories == {"sean-reid/relay-demo", "sean-reid/relay-demo-lean"}
    assert configured._key is not None
    empty = make_advisor({})
    assert empty._repositories == frozenset()
    assert empty._key is None


def test_a_manifest_that_names_another_file_as_the_brief_asks_nothing(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    bundle.files["run.yaml"] = bundle.files["run.yaml"].replace(
        b"brief: brief.md", b"brief: acceptance.json"
    )
    del bundle.files["brief.md"]
    client, _ = ssm(KEY)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.BRIEF
    assert jev.requests == []


@pytest.mark.parametrize("status", [429, 503])
def test_a_retry_after_cannot_make_a_second_request_or_leave_a_sleeping_thread(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev, status: int
) -> None:
    jev.script(*[Reply(status=status, headers={"Retry-After": "30"})] * 3)
    client, _ = ssm(KEY)
    before = threading.active_count()
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        started = time.monotonic()
        response = post_run(api, idp, bundle.store_in(store))
        elapsed = time.monotonic() - started
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.UNAVAILABLE
    time.sleep(0.3)
    assert len(jev.requests) == 1
    assert elapsed < 2
    assert threading.active_count() <= before


def test_a_refusal_of_the_credentials_forgets_the_key_and_one_about_the_content_does_not(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev
) -> None:
    rotated = KEY + "-ROTATED"
    client, stubber = ssm(KEY, rotated)
    jev.script(Reply(status=422), Reply(status=403))
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        reasons = []
        for name in ("one", "two", "three", "four"):
            other = Bundle()
            other.files["brief.md"] = f"# Goal\n\n{name}\n".encode()
            reasons.append(stored(store, post_run(api, idp, other.store_in(store), name)).reason)
    stubber.assert_no_pending_responses()
    assert reasons == [NoAdvice.REFUSED, NoAdvice.REFUSED, None, None]
    keys = [request["headers"]["Authorization"] for request in jev.requests]
    assert keys == [f"Bearer {KEY}", f"Bearer {KEY}", f"Bearer {rotated}", f"Bearer {rotated}"]


def test_a_broken_sdk_import_is_a_stored_reason_and_the_submit_still_answers(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = ssm(KEY)
    monkeypatch.setitem(sys.modules, "relay_routing.jev", None)
    monkeypatch.setitem(sys.modules, "relay_routing.tier_questions", None)
    with local_api(tmp_path / "store", idp, advisor=advisor(jev, client)) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        assert_a_normal_submit(response, store)
        assert stored(store, response).reason is NoAdvice.FAILED
    assert jev.requests == []


def test_the_api_modules_import_without_the_sdk() -> None:
    code = (
        "import sys; sys.modules['typesafe_sdk'] = None; "
        "import relay_api.config, relay_api.app, relay_api.deps, relay_api.uploads, relay_api.handler"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_whatever_the_thread_raises_becomes_a_reason(jev: FakeJev) -> None:
    client, _ = ssm(KEY)

    def load() -> Any:
        raise SystemExit(3)

    record = advisor(jev, client).advise("run-0001", "owner/repo", load)
    assert record.reason is NoAdvice.FAILED
    assert jev.requests == []


class Ssm(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.dumps({"Parameter": {"Name": PARAMETER, "Type": "SecureString", "Value": KEY}})
        payload = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-amz-json-1.1")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        return


def test_reading_the_parameter_never_logs_its_value_even_with_the_root_logger_at_debug(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Ssm)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = boto3.client(
            "ssm",
            region_name="us-east-1",
            endpoint_url=f"http://127.0.0.1:{server.server_address[1]}",
            aws_access_key_id="id",
            aws_secret_access_key="secret",
        )
        names = ("botocore", "botocore.parsers", "botocore.endpoint", "botocore.client", "boto3")
        for name in names:
            monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
        caplog.set_level(logging.DEBUG)
        client.get_parameter(Name=PARAMETER, WithDecryption=True)
        assert KEY in caplog.text
        caplog.clear()
        assert KeySource(PARAMETER, client).get() == KEY
        assert KEY not in caplog.text
    finally:
        server.shutdown()
        server.server_close()
