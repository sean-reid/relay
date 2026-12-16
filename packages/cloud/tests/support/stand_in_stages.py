"""Gives the stand-in the API Gateway v2 call that moto 5 lacks, UpdateStage.

Without it a change to a stage that already exists, such as a new route setting, answers with an
HTML 500 and no plan that edits a stage in place can apply.
"""

import json
from datetime import datetime
from typing import Any
from urllib.parse import unquote

from moto.apigatewayv2.exceptions import BadRequestException
from moto.apigatewayv2.models import Stage
from moto.apigatewayv2.responses import ApiGatewayV2Response

TYPE_RESPONSE = tuple[int, dict[str, Any], str]
FIELDS = {
    "accessLogSettings": "access_log_settings",
    "autoDeploy": "auto_deploy",
    "clientCertificateId": "client_certificate_id",
    "defaultRouteSettings": "default_route_settings",
    "description": "description",
    "routeSettings": "route_settings",
    "stageVariables": "stage_variables",
}


def update_stage(self: ApiGatewayV2Response) -> TYPE_RESPONSE:
    api_id = self.path.split("/")[-3]
    stage: Stage = self.apigatewayv2_backend.get_stage(api_id, unquote(self.path.split("/")[-1]))
    given = json.loads(self.body)
    keys = {route.route_key for route in self.apigatewayv2_backend.get_routes(api_id)}
    for key in given.get("routeSettings", {}):
        if key not in keys:
            raise BadRequestException(f"Unable to find Route by key {key} within the Api")
    for field, attribute in FIELDS.items():
        if field in given:
            setattr(stage, attribute, given[field])
    stage.updated = datetime.now()
    return 200, {}, json.dumps(stage.to_json())


ApiGatewayV2Response.update_stage = update_stage  # type: ignore[attr-defined]
