import pytest

from relay_api.guard import is_public

TOKEN = "v1.abc_-.def"
METHODS = ["GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"]


@pytest.mark.parametrize("method", METHODS)
def test_each_open_route_answers_to_one_method_only(method: str) -> None:
    assert is_public(method, f"/a/{TOKEN}") is (method == "GET")
    assert is_public(method, f"/a/{TOKEN}/choose") is (method == "POST")
    assert is_public(method, "/health") is (method == "GET")


@pytest.mark.parametrize(
    "path",
    [
        "/a/..%2f",
        "/a/../questions",
        "/a/%2e%2e/questions",
        f"/a/{TOKEN}/",
        f"/a/{TOKEN}/choose/",
        f"/a/{TOKEN}/other",
        f"/a/{TOKEN}/choose/x",
        "/a/",
        "/a",
        f"/a/{TOKEN};x",
        f"//a/{TOKEN}",
        f"/A/{TOKEN}",
        "/a/" + "x" * 1025,
    ],
)
def test_no_other_path_is_open(path: str) -> None:
    for method in METHODS:
        assert is_public(method, path) is False
