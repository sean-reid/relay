"""The advice client is imported and its AWS clients built when the function starts, never in a
request, and nothing that fails there stops the API or a submit."""

import builtins
import importlib
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from idp_fixture import FakeIdp
from local_api import local_api

from api_server import call
from bundle_fixture import Bundle
from fake_jev import FakeJev
from relay_api import advice, aws, nudge
from relay_api.advice import KEY_PARAMETER, REPOSITORIES, Advisor, KeySource
from relay_domain.advice import NoAdvice
from relay_routing._http import registered
from relay_store.local import LocalStore

PARAMETER = "/relay/secrets/typesafe-api-key"
KEY = "tsk-live-0123456789-SECRET"
LISTED = {REPOSITORIES: "owner/repo", KEY_PARAMETER: PARAMETER}
WATCHED = ("relay_routing", "typesafe_sdk")


@pytest.fixture
def jev() -> Iterator[FakeJev]:
    fake = FakeJev()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture(autouse=True)
def fresh_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aws, "_CLIENTS", {})
    monkeypatch.setattr(aws, "_SESSION", [])
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fakeaccesskey")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fakesecretkey")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")


def ssm() -> Any:
    client = boto3.client("ssm", region_name="us-east-1")
    stubber = Stubber(client)
    stubber.add_response(
        "get_parameter",
        {"Parameter": {"Value": KEY}},
        {"Name": PARAMETER, "WithDecryption": True},
    )
    stubber.activate()
    return client


def post_run(api: str, idp: FakeIdp, sha: str) -> Any:
    return call(
        api, idp, "POST", "/runs", json={"content_sha256": sha}, headers={"Idempotency-Key": "k"}
    )


def reason_of(store: LocalStore, response: Any) -> NoAdvice | None:
    assert response.status_code == 201
    assert response.json()["run"]["state"] == "queued"
    held = store.advice(response.json()["run"]["run_id"])
    assert held is not None
    return held.reason


def test_a_request_runs_no_import_statement_for_the_advice_client(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor = Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER, ssm()), base_url=jev.url)
    seen: list[str] = []
    real_import, real_module = builtins.__import__, importlib.import_module

    def watching_import(name: str, *args: Any, **kwargs: Any) -> ModuleType:
        if name.split(".")[0] in WATCHED:
            seen.append(name)
        return real_import(name, *args, **kwargs)

    def watching_module(name: str, package: str | None = None) -> ModuleType:
        if name.split(".")[0] in WATCHED:
            seen.append(name)
        return real_module(name, package)

    with local_api(tmp_path / "store", idp, advisor=advisor) as (api, _, store):
        sha = Bundle().store_in(store)
        monkeypatch.setattr(builtins, "__import__", watching_import)
        monkeypatch.setattr(importlib, "import_module", watching_module)
        try:
            response = post_run(api, idp, sha)
        finally:
            monkeypatch.setattr(builtins, "__import__", real_import)
            monkeypatch.setattr(importlib, "import_module", real_module)
        assert reason_of(store, response) is None
    assert len(jev.requests) == 1
    assert seen == []


def test_warming_imports_the_client_and_builds_the_clients_without_a_request_or_a_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("the network was used")

    def no_read(self: KeySource) -> None:
        raise AssertionError("the key was read")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(KeySource, "get", no_read)
    advice.warm(LISTED)
    nudge.warm({nudge.FUNCTION: "starter"})
    assert set(aws._CLIENTS) == {"ssm", "lambda"}
    assert registered() == 0
    assert advice.ssm_client() is aws._CLIENTS["ssm"]
    assert nudge.lambda_client() is aws._CLIENTS["lambda"]


def test_nothing_is_imported_or_built_for_an_environment_without_advice() -> None:
    code = (
        "import sys, os; os.environ.pop('RELAY_ROUTING_REPOSITORIES', None); "
        "os.environ.pop('RELAY_ROUTING_KEY_PARAMETER', None); "
        "os.environ.pop('RELAY_LIFECYCLE_FUNCTION', None); import relay_api.handler as h; "
        "from relay_api import aws; "
        "assert not aws._CLIENTS and 'relay_routing.jev' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_handler_warms_the_client_when_it_is_imported_and_survives_a_broken_sdk() -> None:
    env = {
        REPOSITORIES: "owner/repo",
        KEY_PARAMETER: PARAMETER,
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "fakeaccesskey",
        "AWS_SECRET_ACCESS_KEY": "fakesecretkey",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
    }
    warmed = (
        "import sys; import relay_api.handler; from relay_api import aws; "
        "assert 'relay_routing.jev' in sys.modules and 'ssm' in aws._CLIENTS"
    )
    broken = "import sys; sys.modules['typesafe_sdk'] = None; import relay_api.handler"
    for code in (warmed, broken):
        done = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env
        )
        assert done.returncode == 0, done.stderr


def test_a_failing_import_is_kept_and_stored_as_the_reason(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "relay_routing.jev", None)
    advice.warm(LISTED)
    advisor = Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER, ssm()), base_url=jev.url)
    with local_api(tmp_path / "store", idp, advisor=advisor) as (api, _, store):
        response = post_run(api, idp, Bundle().store_in(store))
        assert reason_of(store, response) is NoAdvice.FAILED
    assert jev.requests == []


def test_a_failing_construction_is_dropped_at_start_and_stored_as_no_key(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise ValueError("no region")

    monkeypatch.setattr(boto3.session, "Session", broken)
    advice.warm(LISTED)
    nudge.warm({nudge.FUNCTION: "starter"})
    assert aws._CLIENTS == {}
    advisor = Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER), base_url=jev.url)
    with local_api(tmp_path / "store", idp, advisor=advisor) as (api, _, store):
        response = post_run(api, idp, Bundle().store_in(store))
        assert reason_of(store, response) is NoAdvice.NO_KEY
    assert jev.requests == []


def test_a_client_that_failed_to_build_at_start_is_built_when_the_key_is_first_needed(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = boto3.session.Session
    monkeypatch.setattr(boto3.session, "Session", lambda: (_ for _ in ()).throw(OSError()))
    advice.warm(LISTED)
    monkeypatch.setattr(boto3.session, "Session", real)
    assert aws._CLIENTS == {}
    assert advice.ssm_client() is aws._CLIENTS["ssm"]


def test_an_upload_takes_its_brief_from_the_verified_bytes_and_a_repeat_reads_the_file(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor = Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER, ssm()), base_url=jev.url)
    with local_api(tmp_path / "store", idp, advisor=advisor) as (api, _, store):
        bundle = Bundle()
        upload_id = bundle.upload(store)
        sha = bundle.index().content_sha256

        def no_file(*_: Any, **__: Any) -> None:
            raise AssertionError("the brief was read from its file")

        monkeypatch.setattr(store, "input_file", no_file)
        response = call(
            api,
            idp,
            "POST",
            "/runs",
            json={"upload_id": upload_id, "content_sha256": sha},
            headers={"Idempotency-Key": "one"},
        )
        assert reason_of(store, response) is None
    assert "Implement the reachability API." in jev.requests[0]["body"]["state"]


def test_an_import_that_failed_is_tried_again_on_the_next_ask(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = ssm()
    monkeypatch.setitem(sys.modules, "relay_routing.jev", None)
    advisor = Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER, client), base_url=jev.url)
    with local_api(tmp_path / "store", idp, advisor=advisor) as (api, _, store):
        first = post_run(api, idp, Bundle().store_in(store))
        assert reason_of(store, first) is NoAdvice.FAILED
        monkeypatch.delitem(sys.modules, "relay_routing.jev")
        other = Bundle()
        other.files["brief.md"] = b"# Goal\n\nAnother.\n"
        second = call(
            api,
            idp,
            "POST",
            "/runs",
            json={"content_sha256": other.store_in(store)},
            headers={"Idempotency-Key": "two"},
        )
        assert reason_of(store, second) is None
