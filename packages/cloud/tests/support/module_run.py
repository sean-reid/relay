"""What the tests of `relay-cloud module` share."""

import json
from typing import Any

from aws_sandbox import REGION
from relay_cloud import bucket, module_record
from stand_in_world import ACCOUNT, Moto, Result

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
HEADING = "Paste this into your Terraform or OpenTofu stack:"
CLOSING = "Apply it as usual, then run: uv run relay-cloud finish"


def block_of(result: Result) -> str:
    text = result.output.replace("\r\n", "\n")
    return text.split(HEADING + "\n\n", 1)[1].split("\n" + CLOSING, 1)[0]


def relay_parameters(moto: Moto) -> list[tuple[str, str]]:
    pages = moto.client("ssm").get_paginator("describe_parameters").paginate()
    return [
        (p["Name"], p["Type"])
        for page in pages
        for p in page["Parameters"]
        if p["Name"].startswith("/relay/")
    ]


def record_of(moto: Moto) -> dict[str, Any]:
    body = moto.client("s3").get_object(Bucket=BUCKET, Key=module_record.KEY)["Body"].read()
    loaded: dict[str, Any] = json.loads(body)
    return loaded
