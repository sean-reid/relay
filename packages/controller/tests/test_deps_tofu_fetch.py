"""The fetch program that runs in the container, driven here with a stand-in for urlopen."""

import hashlib
import io
import json
import platform
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_controller import deps_tofu_fetch as fetch_program
from relay_controller.deps_tofu_fetch import ADDRESS, OutageError, ProviderError

ADDR = "registry.opentofu.org/hashicorp/null"
BODY = b"PK package bytes"
DIGEST = hashlib.sha256(BODY).hexdigest()
API = "https://registry.opentofu.org/v1/providers/hashicorp/null/3.3.2/download/linux/arm64"


class Reply(io.BytesIO):
    def __init__(self, data: bytes, length: str | None = None) -> None:
        super().__init__(data)
        self.headers = {"Content-Length": length if length is not None else str(len(data))}

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def answer(url: str = "https://github.com/pkg.zip", shasum: str = DIGEST) -> bytes:
    return json.dumps({"download_url": url, "shasum": shasum}).encode()


def serve(monkeypatch: pytest.MonkeyPatch, routes: dict[str, Callable[[], Any]]) -> list[str]:
    asked: list[str] = []

    def urlopen(request: Any, timeout: float) -> Any:
        asked.append(request.full_url)
        found = routes[request.full_url]()
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return asked


def fetch_one(tmp_path: Path) -> Path:
    fetch_program.fetch_one(ADDR, "3.3.2", "arm64", str(tmp_path))
    return (
        tmp_path
        / "registry.opentofu.org/hashicorp/null/terraform-provider-null_3.3.2_linux_arm64.zip"
    )


def test_a_package_streams_to_the_layout_of_a_packed_mirror_and_its_digest_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(
        monkeypatch,
        {API: lambda: Reply(answer()), "https://github.com/pkg.zip": lambda: Reply(BODY)},
    )
    assert fetch_one(tmp_path).read_bytes() == BODY


def test_a_relative_download_url_is_resolved_against_the_registry_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = serve(
        monkeypatch,
        {
            API: lambda: Reply(answer("/files/pkg.zip")),
            "https://registry.opentofu.org/files/pkg.zip": lambda: Reply(BODY),
        },
    )
    assert fetch_one(tmp_path).read_bytes() == BODY
    assert asked[-1] == "https://registry.opentofu.org/files/pkg.zip"


def test_a_package_that_does_not_match_the_registrys_checksum_is_refused_and_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(
        monkeypatch,
        {
            API: lambda: Reply(answer(shasum="0" * 64)),
            "https://github.com/pkg.zip": lambda: Reply(BODY),
        },
    )
    with pytest.raises(ProviderError, match="does not match the checksum"):
        fetch_one(tmp_path)
    assert not list(tmp_path.rglob("*.zip"))


def test_a_download_url_that_is_not_https_is_refused_without_a_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = serve(monkeypatch, {API: lambda: Reply(answer("http://github.com/pkg.zip"))})
    with pytest.raises(ProviderError, match="not https"):
        fetch_one(tmp_path)
    assert asked == [API]


def test_a_body_over_the_limit_is_refused_as_it_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fetch_program, "MAX_PACKAGE_BYTES", 8)
    serve(
        monkeypatch,
        {API: lambda: Reply(answer()), "https://github.com/pkg.zip": lambda: Reply(BODY)},
    )
    with pytest.raises(ProviderError, match="is over"):
        fetch_one(tmp_path)


@pytest.mark.parametrize(
    "data",
    [
        b"<html>",
        b"[1, 2]",
        b'"text"',
        b"{}",
        json.dumps({"download_url": 1, "shasum": 2}).encode(),
        answer(shasum="xyz"),
    ],
)
def test_an_answer_that_is_not_a_package_description_is_refused_with_the_provider_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    serve(monkeypatch, {API: lambda: Reply(data)})
    with pytest.raises(ProviderError, match=r"hashicorp/null 3\.3\.2"):
        fetch_one(tmp_path)


def test_a_missing_package_is_refused_and_a_server_error_is_an_outage_after_three_tries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def error(code: int) -> Callable[[], Exception]:
        return lambda: urllib.error.HTTPError(API, code, "x", {}, None)  # type: ignore[arg-type]

    serve(monkeypatch, {API: error(404)})
    with pytest.raises(ProviderError, match="answered 404"):
        fetch_one(tmp_path)
    asked = serve(monkeypatch, {API: error(503)})
    with pytest.raises(OutageError, match="503"):
        fetch_one(tmp_path)
    assert asked == [API] * 3


def test_a_proxy_refusal_of_a_redirect_host_is_a_refusal_not_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden"))
    serve(
        monkeypatch, {API: lambda: Reply(answer()), "https://github.com/pkg.zip": lambda: refusal}
    )
    with pytest.raises(ProviderError, match="host the proxy refused"):
        fetch_one(tmp_path)


def test_a_short_body_is_retried_and_then_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = serve(monkeypatch, {API: lambda: Reply(answer(), length="9999")})
    with pytest.raises(OutageError):
        fetch_one(tmp_path)
    assert len(asked) == 3


@pytest.mark.parametrize(
    ("address", "ok"),
    [
        (ADDR, True),
        ("registry.terraform.io/hashicorp/aws", True),
        ("registry..opentofu.org/hashicorp/null", False),
        (".registry.org/hashicorp/null", False),
        ("-x.org/hashicorp/null", False),
        ("registry.opentofu.org/../null", False),
        ("registry.opentofu.org/hashicorp", False),
    ],
)
def test_the_address_pattern_rejects_dot_dot_and_leading_dots_in_a_host(
    address: str, ok: bool
) -> None:
    assert bool(ADDRESS.fullmatch(address)) is ok


def test_the_program_exits_3_for_a_refusal_and_4_for_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "list.txt"
    listing.write_text(f"{ADDR} 3.3.2 zh:{'a' * 64}\n")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    serve(monkeypatch, {API: lambda: Reply(b"<html>")})
    assert fetch_program.fetch(str(listing), str(tmp_path / "out")) == 3
    assert "relay-fetch: refused" in capsys.readouterr().err
    serve(monkeypatch, {API: lambda: urllib.error.HTTPError(API, 500, "x", {}, None)})  # type: ignore[arg-type]
    assert fetch_program.fetch(str(listing), str(tmp_path / "out")) == 4
    assert "relay-fetch:" in capsys.readouterr().err
