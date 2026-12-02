import threading
import time
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import boto3
import deploy_api as api
import pytest
from botocore.stub import Stubber

FUNCTION = "relay-api"
SHA = "abc123"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_LAMBDA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(api, "CHECK_PAUSE", 0.0)
    monkeypatch.setattr(api, "CHECK_TIMEOUT", 0.5)


@pytest.fixture
def lam(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stubber]:
    client = boto3.client(
        "lambda",
        region_name="us-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    monkeypatch.setattr(api, "make_client", lambda: client)
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


@pytest.fixture
def zip_path(tmp_path: Path) -> Path:
    path = tmp_path / "relay-api.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("relay_api/__init__.py", "")
        archive.writestr("relay_api/handler.py", "")
    return path


@pytest.fixture
def no_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "make_client", lambda: pytest.fail("no client for bad input"))


def argv(zip_path: Path, *extra: str) -> list[str]:
    return ["--zip", str(zip_path), "--function", FUNCTION, *extra]


def got_alias(stub: Stubber, version: str = "7", zipped: bool = True) -> None:
    stub.add_response(
        "get_alias",
        {"FunctionVersion": version, "RevisionId": "rev-1"},
        {"FunctionName": FUNCTION, "Name": "live"},
    )
    if zipped:
        got_handler(stub)


def got_handler(stub: Stubber, handler: str = "relay_api.handler.handler") -> None:
    stub.add_response(
        "get_function_configuration", {"Handler": handler}, {"FunctionName": FUNCTION}
    )


def uploaded(stub: Stubber, zip_path: Path) -> None:
    stub.add_response(
        "update_function_code",
        {"CodeSha256": SHA},
        {"FunctionName": FUNCTION, "ZipFile": zip_path.read_bytes()},
    )


def status(stub: Stubber, value: str, reason: str | None = None) -> None:
    body: dict[str, Any] = {"LastUpdateStatus": value}
    if reason:
        body["LastUpdateStatusReasonCode"] = reason
    stub.add_response("get_function_configuration", body, {"FunctionName": FUNCTION})


def published(stub: Stubber) -> None:
    stub.add_response(
        "publish_version",
        {"Version": "8"},
        {"FunctionName": FUNCTION, "CodeSha256": SHA},
    )


def test_deploys_in_order_and_prints_the_version(
    lam: Stubber, zip_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    got_alias(lam)
    uploaded(lam, zip_path)
    status(lam, "InProgress")
    status(lam, "Successful")
    published(lam)
    lam.add_response(
        "update_alias",
        {},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8", "RevisionId": "rev-1"},
    )
    assert api.main(argv(zip_path)) == 0
    out = capsys.readouterr().out
    assert "published version 8" in out
    assert "live now serves version 8" in out


def test_dry_run_only_reads_the_alias(
    lam: Stubber, zip_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    got_alias(lam)
    assert api.main(argv(zip_path, "--dry-run")) == 0
    assert "dry run, nothing changed" in capsys.readouterr().out


def test_alias_lookup_failure_changes_nothing(lam: Stubber, zip_path: Path) -> None:
    lam.add_client_error("get_alias", "ResourceNotFoundException")
    assert api.main(argv(zip_path)) == 1


def test_upload_failure_publishes_nothing(lam: Stubber, zip_path: Path) -> None:
    got_alias(lam)
    lam.add_client_error("update_function_code", "AccessDeniedException")
    assert api.main(argv(zip_path)) == 1


def test_failed_update_status_publishes_nothing(
    lam: Stubber, zip_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    got_alias(lam)
    uploaded(lam, zip_path)
    status(lam, "Failed", "InvalidZipFileException")
    assert api.main(argv(zip_path)) == 1
    assert "InvalidZipFileException" in capsys.readouterr().err


def test_update_that_never_finishes_times_out(
    lam: Stubber,
    zip_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = iter([0.0, 1.0, 200.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    got_alias(lam)
    uploaded(lam, zip_path)
    status(lam, "InProgress")
    status(lam, "InProgress")
    assert api.main(argv(zip_path)) == 1
    assert "still InProgress" in capsys.readouterr().err


def test_publish_failure_leaves_the_alias(lam: Stubber, zip_path: Path) -> None:
    got_alias(lam)
    uploaded(lam, zip_path)
    status(lam, "Successful")
    lam.add_client_error("publish_version", "ServiceException")
    assert api.main(argv(zip_path)) == 1


def test_alias_failure_says_the_old_version_stays_live(
    lam: Stubber, zip_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    got_alias(lam)
    uploaded(lam, zip_path)
    status(lam, "Successful")
    published(lam)
    lam.add_client_error("update_alias", "PreconditionFailedException")
    assert api.main(argv(zip_path)) == 1
    err = capsys.readouterr().err
    assert "version 8 is published but live was not moved" in err
    assert "stays at version 7" in err
    assert "PreconditionFailedException" in err


@pytest.mark.usefixtures("no_client")
def test_a_zip_over_the_limit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "big.zip"
    path.write_bytes(b"x" * 100)
    monkeypatch.setattr(api, "SIZE_LIMIT", 99)
    assert api.main(argv(path)) == 2
    assert "over the 99 byte limit" in capsys.readouterr().err


def test_the_limit_matches_the_packaging_script() -> None:
    script = (Path(api.__file__).parent / "package-api.sh").read_text()
    assert f"limit=$(({api.SIZE_LIMIT // 1024 // 1024} * 1024 * 1024))" in script


@pytest.mark.usefixtures("no_client")
@pytest.mark.parametrize("make", ["missing", "not-a-zip"])
def test_bad_zips_are_refused_without_a_client(tmp_path: Path, make: str) -> None:
    path = tmp_path / "x.zip"
    if make == "not-a-zip":
        path.write_text("plain text")
    assert api.main(argv(path)) == 2


@pytest.mark.usefixtures("no_client")
def test_an_empty_function_name_is_refused(zip_path: Path) -> None:
    assert api.main(["--zip", str(zip_path), "--function", " "]) == 2


def test_missing_arguments_exit_2() -> None:
    with pytest.raises(SystemExit) as raised:
        api.main([])
    assert raised.value.code == 2


@pytest.mark.usefixtures("no_client")
def test_an_ambient_endpoint_is_refused(zip_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_LAMBDA", "http://localhost:1")
    assert api.main(argv(zip_path)) == 2


def test_a_missing_update_status_is_an_error(
    lam: Stubber, zip_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    got_alias(lam)
    uploaded(lam, zip_path)
    lam.add_response("get_function_configuration", {}, {"FunctionName": FUNCTION})
    assert api.main(argv(zip_path)) == 1
    assert "no LastUpdateStatus" in capsys.readouterr().err


class Answers:
    def __init__(
        self, statuses: list[int], delay: float = 0.0, content: bytes = b'{"version": "1.2.3"}'
    ) -> None:
        self.statuses, self.delay, self.content, self.seen = statuses, delay, content, 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                threading.Event().wait(outer.delay)
                index = min(outer.seen, len(outer.statuses) - 1)
                outer.seen += 1
                status = outer.statuses[index]
                body = outer.content if status == 200 else b""
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *_args: object) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/runs"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def answers() -> Iterator[Any]:
    made: list[Answers] = []

    def make(statuses: list[int], delay: float = 0.0, **extra: Any) -> Answers:
        made.append(Answers(statuses, delay, **extra))
        return made[-1]

    yield make
    for item in made:
        item.close()


def moved_forward(stub: Stubber, zip_path: Path) -> None:
    got_alias(stub)
    uploaded(stub, zip_path)
    status(stub, "Successful")
    published(stub)
    stub.add_response(
        "update_alias",
        {"RevisionId": "rev-2"},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8", "RevisionId": "rev-1"},
    )


def rolled_back(stub: Stubber) -> None:
    stub.add_response(
        "update_alias",
        {"RevisionId": "rev-3"},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "7", "RevisionId": "rev-2"},
    )


def test_a_200_with_a_version_keeps_the_new_version(
    lam: Stubber, zip_path: Path, answers: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    server = answers([503, 200])
    moved_forward(lam, zip_path)
    assert api.main(argv(zip_path, "--check-url", server.url)) == 0
    assert server.seen == 2
    assert "live now serves version 8 (HTTP 200, version 1.2.3)" in capsys.readouterr().out


@pytest.mark.parametrize("statuses", [[500], [502, 503, 504, 500, 500]])
def test_a_5xx_on_every_try_moves_live_back(
    lam: Stubber,
    zip_path: Path,
    answers: Any,
    statuses: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = answers(statuses)
    moved_forward(lam, zip_path)
    rolled_back(lam)
    assert api.main(argv(zip_path, "--check-url", server.url)) == 1
    assert server.seen == api.CHECK_TRIES
    assert "live is at version 7; version 8 was rejected" in capsys.readouterr().err


def test_a_refused_connection_moves_live_back(
    lam: Stubber, zip_path: Path, answers: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    server = answers([401])
    url = server.url
    server.close()
    moved_forward(lam, zip_path)
    rolled_back(lam)
    assert api.main(argv(zip_path, "--check-url", url)) == 1
    assert "was rejected (no answer)" in capsys.readouterr().err


def test_a_timeout_moves_live_back(lam: Stubber, zip_path: Path, answers: Any) -> None:
    server = answers([401], delay=1.5)
    moved_forward(lam, zip_path)
    rolled_back(lam)
    assert api.main(argv(zip_path, "--check-url", server.url)) == 1


@pytest.mark.parametrize(
    ("status", "content", "detail"),
    [
        (401, b"", "HTTP 401"),
        (403, b"", "HTTP 403"),
        (404, b"", "HTTP 404"),
        (200, b"<html>ok</html>", "HTTP 200 without a version"),
        (200, b'{"version": ""}', "HTTP 200 without a version"),
        (200, b'{"status": "ok"}', "HTTP 200 without a version"),
        (200, b'["version"]', "HTTP 200 without a version"),
    ],
)
def test_anything_but_a_200_with_a_version_moves_live_back(
    lam: Stubber,
    zip_path: Path,
    answers: Any,
    status: int,
    content: bytes,
    detail: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = answers([status], content=content)
    moved_forward(lam, zip_path)
    rolled_back(lam)
    assert api.main(argv(zip_path, "--check-url", server.url)) == 1
    assert server.seen == api.CHECK_TRIES
    err = capsys.readouterr().err
    assert f"live is at version 7; version 8 was rejected ({detail})" in err


def test_a_failed_rollback_says_which_version_is_live(
    lam: Stubber, zip_path: Path, answers: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    server = answers([500])
    moved_forward(lam, zip_path)
    lam.add_client_error("update_alias", "PreconditionFailedException")
    assert api.main(argv(zip_path, "--check-url", server.url)) == 1
    err = capsys.readouterr().err
    assert "could not be moved back" in err
    assert "still at version 8" in err


@pytest.mark.usefixtures("no_client")
def test_a_plain_http_check_url_is_refused() -> None:
    assert (
        api.main(["--republish", "--function", FUNCTION, "--check-url", "http://example.com"]) == 2
    )


def test_republish_publishes_current_code_without_uploading(
    lam: Stubber, answers: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    server = answers([200])
    got_alias(lam, zipped=False)
    lam.add_response(
        "get_function_configuration",
        {"LastUpdateStatus": "Successful", "CodeSha256": SHA},
        {"FunctionName": FUNCTION},
    )
    published(lam)
    lam.add_response(
        "update_alias",
        {"RevisionId": "rev-2"},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8", "RevisionId": "rev-1"},
    )
    assert api.main(["--republish", "--function", FUNCTION, "--check-url", server.url]) == 0
    assert "live now serves version 8" in capsys.readouterr().out


def test_republish_rolls_back_too(lam: Stubber, answers: Any) -> None:
    server = answers([500])
    got_alias(lam, zipped=False)
    lam.add_response(
        "get_function_configuration",
        {"LastUpdateStatus": "Successful", "CodeSha256": SHA},
        {"FunctionName": FUNCTION},
    )
    published(lam)
    lam.add_response(
        "update_alias",
        {"RevisionId": "rev-2"},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8", "RevisionId": "rev-1"},
    )
    rolled_back(lam)
    assert api.main(["--republish", "--function", FUNCTION, "--check-url", server.url]) == 1


@pytest.mark.usefixtures("no_client")
def test_zip_and_republish_together_exit_2(zip_path: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        api.main(argv(zip_path, "--republish"))
    assert raised.value.code == 2


def zip_of(tmp_path: Path, *names: str) -> Path:
    path = tmp_path / "other.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "")
    return path


@pytest.mark.parametrize(
    ("handler", "names"),
    [
        ("relay_api.handler.handler", ("relay_broker/handler.py",)),
        ("relay_broker.handler.handle", ("relay_api/handler.py",)),
        ("relay_broker.handler.handle", ("relay_broker/handler.py", "relay_api/handler.py")),
        ("relay_api.handler.handler", ("relay_api/handler.py", "relay_broker/handler.py")),
        ("relay_lifecycle.handler.handle", ("relay_broker/handler.py",)),
    ],
)
def test_a_zip_that_is_not_the_functions_package_is_refused_before_any_upload(
    lam: Stubber, tmp_path: Path, handler: str, names: tuple[str, ...]
) -> None:
    got_alias(lam, zipped=False)
    got_handler(lam, handler)
    assert api.main(argv(zip_of(tmp_path, *names))) == 2


def test_the_broker_zip_goes_to_the_broker_function_and_the_api_zip_to_the_api(
    lam: Stubber, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broker = zip_of(tmp_path, "relay_broker/handler.py", "relay_publish/__init__.py")
    got_alias(lam, zipped=False)
    got_handler(lam, "relay_broker.handler.handle")
    uploaded(lam, broker)
    status(lam, "Successful")
    published(lam)
    lam.add_response(
        "update_alias",
        {},
        {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8", "RevisionId": "rev-1"},
    )
    assert api.main(argv(broker)) == 0
    assert "live now serves version 8" in capsys.readouterr().out


def test_a_dry_run_makes_the_same_check(lam: Stubber, tmp_path: Path) -> None:
    got_alias(lam, zipped=False)
    got_handler(lam, "relay_broker.handler.handle")
    assert api.main(argv(zip_of(tmp_path, "relay_api/handler.py"), "--dry-run")) == 2


@pytest.mark.parametrize(
    "handler",
    [
        "relay_api.handler.handler",
        "relay_lifecycle.handler.handle",
        "relay_notify.handler.handle",
    ],
)
def test_the_api_zip_is_accepted_for_every_function_it_ships_in(
    tmp_path: Path, handler: str
) -> None:
    class Client:
        def get_function_configuration(self, FunctionName: str) -> dict[str, str]:  # noqa: N803
            return {"Handler": handler}

    names = (
        "relay_api/handler.py",
        "relay_lifecycle/handler.py",
        "relay_notify/handler.py",
        "relay_store/__init__.py",
    )
    api.require_handler(Client(), "any", zip_of(tmp_path, *names).read_bytes())
