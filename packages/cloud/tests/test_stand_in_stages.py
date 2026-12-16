"""The stand-in changes a stage in place, as API Gateway does."""

from typing import Any

import pytest
from botocore.exceptions import ClientError

from stand_in_world import Moto

HEALTH = "GET /health"
TOKEN = "GET /a/{token}"


def stage_with_routes(moto: Moto) -> tuple[Any, str]:
    moto.reset()
    gateway = moto.client("apigatewayv2")
    api = gateway.create_api(Name="stages", ProtocolType="HTTP")["ApiId"]
    for key in (HEALTH, TOKEN):
        gateway.create_route(ApiId=api, RouteKey=key)
    gateway.create_stage(
        ApiId=api,
        StageName="$default",
        AutoDeploy=True,
        Description="first",
        RouteSettings={HEALTH: {"ThrottlingRateLimit": 2.0}},
    )
    return gateway, api


def test_a_stage_takes_new_route_settings_and_keeps_the_rest(stand_in_server: Moto) -> None:
    gateway, api = stage_with_routes(stand_in_server)
    gateway.update_stage(
        ApiId=api,
        StageName="$default",
        RouteSettings={
            HEALTH: {"ThrottlingRateLimit": 2.0},
            TOKEN: {"ThrottlingRateLimit": 3.0, "ThrottlingBurstLimit": 5},
        },
    )
    stage = gateway.get_stage(ApiId=api, StageName="$default")
    assert stage["RouteSettings"][TOKEN] == {"ThrottlingRateLimit": 3.0, "ThrottlingBurstLimit": 5}
    assert stage["RouteSettings"][HEALTH] == {"ThrottlingRateLimit": 2.0}
    assert stage["AutoDeploy"] is True


def test_an_update_without_route_settings_leaves_them_and_changes_only_what_it_names(
    stand_in_server: Moto,
) -> None:
    gateway, api = stage_with_routes(stand_in_server)
    gateway.update_stage(ApiId=api, StageName="$default", Description="second")
    stage = gateway.get_stage(ApiId=api, StageName="$default")
    assert stage["Description"] == "second"
    assert stage["RouteSettings"] == {HEALTH: {"ThrottlingRateLimit": 2.0}}
    assert stage["AutoDeploy"] is True


def test_route_settings_replace_the_whole_map(stand_in_server: Moto) -> None:
    gateway, api = stage_with_routes(stand_in_server)
    gateway.update_stage(
        ApiId=api, StageName="$default", RouteSettings={TOKEN: {"ThrottlingRateLimit": 3.0}}
    )
    stage = gateway.get_stage(ApiId=api, StageName="$default")
    assert stage["RouteSettings"] == {TOKEN: {"ThrottlingRateLimit": 3.0}}


def test_route_settings_for_a_route_the_api_lacks_are_refused_and_change_nothing(
    stand_in_server: Moto,
) -> None:
    gateway, api = stage_with_routes(stand_in_server)
    with pytest.raises(ClientError) as refused:
        gateway.update_stage(
            ApiId=api,
            StageName="$default",
            Description="second",
            RouteSettings={"GET /nowhere": {"ThrottlingRateLimit": 1.0}},
        )
    assert refused.value.response["Error"]["Code"] == "BadRequestException"
    stage = gateway.get_stage(ApiId=api, StageName="$default")
    assert stage["Description"] == "first"
    assert stage["RouteSettings"] == {HEALTH: {"ThrottlingRateLimit": 2.0}}
