from collections.abc import Iterator

import httpx2
import pytest
from idp_fixture import FakeIdp

from api_server import access_token

pytestmark = pytest.mark.docker


def refused(response: httpx2.Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "unauthorized"


def test_an_unknown_path_without_a_token_is_401_not_404(api: str) -> None:
    refused(httpx2.get(api + "/nowhere"))


def test_a_wrong_method_without_a_token_is_401_not_405(api: str) -> None:
    refused(httpx2.put(api + "/health"))


def test_an_unknown_path_with_a_token_is_still_404(api: str, idp: FakeIdp) -> None:
    response = httpx2.get(
        api + "/nowhere", headers={"Authorization": f"Bearer {access_token(idp)}"}
    )
    assert response.status_code == 404


def chunks(total: int) -> Iterator[bytes]:
    for _ in range(total // 65536):
        yield b"x" * 65536


def test_a_chunked_body_over_five_mebibytes_is_413_like_a_declared_one(
    api: str, idp: FakeIdp
) -> None:
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.post(api + "/uploads", content=chunks(6 << 20), headers=headers, timeout=20)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "too_large"


def test_a_small_chunked_body_reaches_the_route(api: str, idp: FakeIdp) -> None:
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.post(api + "/uploads", content=iter([b"{}"]), headers=headers, timeout=20)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


def test_a_chunked_body_without_a_token_is_401_before_it_is_read(api: str) -> None:
    refused(httpx2.post(api + "/uploads", content=chunks(6 << 20), timeout=20))
