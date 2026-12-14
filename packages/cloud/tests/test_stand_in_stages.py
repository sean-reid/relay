"""The stand-in changes a stage in place, as API Gateway does."""

from stand_in_world import Moto


def test_a_stage_takes_new_route_settings_and_keeps_the_rest(stand_in_server: Moto) -> None:
    stand_in_server.reset()
    gateway = stand_in_server.client("apigatewayv2")
    api = gateway.create_api(Name="stages", ProtocolType="HTTP")["ApiId"]
    gateway.create_stage(
        ApiId=api,
        StageName="$default",
        AutoDeploy=True,
        RouteSettings={"GET /health": {"ThrottlingRateLimit": 2.0}},
    )
    gateway.update_stage(
        ApiId=api,
        StageName="$default",
        RouteSettings={
            "GET /health": {"ThrottlingRateLimit": 2.0},
            "GET /a/{token}": {"ThrottlingRateLimit": 3.0, "ThrottlingBurstLimit": 5},
        },
    )
    stage = gateway.get_stage(ApiId=api, StageName="$default")
    assert stage["RouteSettings"]["GET /a/{token}"] == {
        "ThrottlingRateLimit": 3.0,
        "ThrottlingBurstLimit": 5,
    }
    assert stage["RouteSettings"]["GET /health"] == {"ThrottlingRateLimit": 2.0}
    assert stage["AutoDeploy"] is True
