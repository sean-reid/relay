"""Whether the API says relay may publish to a repository, as the token function would."""

import json
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from idp_fixture import FakeIdp
from local_api import local_api

import relay_api.publishing as publishing
from api_server import call

CASES = json.loads((Path(__file__).parents[3] / "fixtures" / "repository-lists.json").read_text())
PARAMETER = "/relay/config/broker_repositories"
ENVIRON = {"RELAY_BROKER_REPOSITORIES_PARAMETER": PARAMETER}


class Ssm:
    def __init__(self, value: str | None, refused: str | None = None) -> None:
        self.value = value
        self.refused = refused
        self.asked: list[str] = []

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        self.asked.append(Name)
        code = self.refused or (None if self.value is not None else "ParameterNotFound")
        if code:
            raise ClientError({"Error": {"Code": code}}, "GetParameter")
        return {"Parameter": {"Value": self.value}}


def reading(monkeypatch: pytest.MonkeyPatch, ssm: Ssm) -> Any:
    monkeypatch.setattr(publishing, "ssm_client", lambda: ssm)
    return publishing.listed_repositories(ENVIRON)


def allowed(tmp_path: Path, idp: FakeIdp, read: Any, repository: str) -> Any:
    with local_api(tmp_path / "store", idp, repositories=read) as (api, _, _):
        response = call(
            api, idp, "GET", "/repositories/publishing", params={"repository": repository}
        )
    assert response.status_code == 200, response.text
    return response.json()["allowed"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_api_lists_a_repository_as_the_cases_say(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, idp: FakeIdp, case: dict[str, Any]
) -> None:
    ssm = Ssm(case["value"])
    read = reading(monkeypatch, ssm)
    assert allowed(tmp_path, idp, read, "octo-org/example") is case["listed"]
    assert ssm.asked == [PARAMETER]


def test_a_role_without_the_permission_cannot_tell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, idp: FakeIdp
) -> None:
    read = reading(monkeypatch, Ssm(None, refused="AccessDeniedException"))
    assert allowed(tmp_path, idp, read, "octo-org/example") is None


def told(tmp_path: Path, idp: FakeIdp, environ: dict[str, str]) -> Any:
    read = publishing.listed_repositories(environ)
    with local_api(tmp_path / "store", idp, repositories=read) as (api, _, _):
        response = call(
            api,
            idp,
            "GET",
            "/repositories/publishing",
            params={"repository": "octo-org/example"},
        )
    found = response.json()
    return found["configured"], found["allowed"]


def test_an_install_with_no_worker_has_no_list(tmp_path: Path, idp: FakeIdp) -> None:
    assert told(tmp_path, idp, {}) == (False, None)


def test_a_worker_whose_list_is_not_named_yet_cannot_tell(tmp_path: Path, idp: FakeIdp) -> None:
    environ = {"RELAY_LIFECYCLE_FUNCTION": "relay-lifecycle"}
    assert told(tmp_path, idp, environ) == (True, None)


def test_a_name_that_is_no_repository_is_refused(tmp_path: Path, idp: FakeIdp) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, _):
        response = call(api, idp, "GET", "/repositories/publishing", params={"repository": "x"})
    assert response.status_code == 400
