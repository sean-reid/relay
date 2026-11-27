"""Publish the built dashboard to its bucket.

    uv run python scripts/deploy_dashboard.py --outputs outputs.json [--dist DIR] [--prune]
        [--dry-run] [--no-invalidate]

--outputs is the file saved from `tofu output -json`. Credentials and region come from the
standard AWS chain. Exit 2 is bad input, 1 is a failed upload.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ParamValidationError

from relay_store.backend import S3_ENDPOINT, endpoint_override
from relay_store.clients import s3_client
from relay_store.errors import StoreError

REQUIRED_FILES = ("index.html", "sw.js", "manifest.webmanifest")
LAST = ("config.json", "manifest.webmanifest", "sw.js", "index.html")
NO_CACHE = "no-cache"
IMMUTABLE = "public, max-age=31536000, immutable"
DEFAULT_CACHE = "public, max-age=3600"
INVALIDATE = ("/index.html", "/sw.js", "/config.json", "/manifest.webmanifest", "/")
STAMP = re.compile(r'"relay-shell-[0-9a-f]{12}"')
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json",
    ".txt": "text/plain; charset=utf-8",
}
OUTPUTS = (
    "api_url",
    "auth_url",
    "dashboard_client_id",
    "api_scopes",
    "dashboard_bucket",
    "dashboard_distribution_id",
)


class InputError(Exception):
    pass


@dataclass(frozen=True)
class Remote:
    etag: str
    cache_control: str | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class Action:
    kind: str
    key: str
    body: bytes = b""
    cache_control: str = ""
    content_type: str = ""


def read_outputs(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        raise InputError(f"{path} is not readable JSON from `tofu output -json`") from None
    values: dict[str, Any] = {}
    for name in OUTPUTS:
        entry = raw.get(name) if isinstance(raw, dict) else None
        if not isinstance(entry, dict) or "value" not in entry:
            raise InputError(f"output {name} is missing from {path}")
        values[name] = entry["value"]
    for name in OUTPUTS:
        if name != "api_scopes" and not (isinstance(values[name], str) and values[name]):
            raise InputError(f"output {name} must be a non-empty string")
    return values


def scope_string(scopes: object) -> str:
    items = list(scopes.values()) if isinstance(scopes, dict) else scopes
    if not isinstance(items, list) or not items or not all(isinstance(s, str) and s for s in items):
        raise InputError("output api_scopes must be a non-empty list or map of strings")
    return " ".join(["openid", "email", *items])


def _https_origin(name: str, value: str) -> str:
    parts = urlsplit(value)
    loopback = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    if not (parts.scheme == "https" or loopback) or not parts.hostname:
        raise InputError(f"output {name} must be an https URL")
    return parts.geturl().rstrip("/")


def build_config(outputs: Mapping[str, Any]) -> bytes:
    config = {
        "apiUrl": _https_origin("api_url", outputs["api_url"]),
        "authUrl": _https_origin("auth_url", outputs["auth_url"]),
        "clientId": outputs["dashboard_client_id"],
        "scopes": scope_string(outputs["api_scopes"]),
    }
    return (json.dumps(config, indent=2) + "\n").encode()


def cache_control(key: str) -> str:
    if key.startswith("assets/"):
        return IMMUTABLE
    return NO_CACHE if key in LAST else DEFAULT_CACHE


def content_type(key: str) -> str:
    return TYPES[Path(key).suffix.lower()]


def read_dist(dist: Path) -> dict[str, bytes]:
    missing = [name for name in REQUIRED_FILES if not (dist / name).is_file()]
    if missing:
        raise InputError(f"{dist} lacks {', '.join(missing)}; run npm run build in dashboard")
    found = sorted(dist.rglob("*"))
    links = [p for p in found if p.is_symlink()]
    if links:
        raise InputError(f"{links[0]} is a symlink; dist must hold plain files")
    try:
        files = {p.relative_to(dist).as_posix(): p.read_bytes() for p in found if p.is_file()}
    except OSError as error:
        raise InputError(f"{error.filename or dist} cannot be read") from None
    if not STAMP.search(files["sw.js"].decode(errors="replace")):
        raise InputError(f"{dist}/sw.js carries no build stamp; run npm run build in dashboard")
    unknown = [k for k in files if Path(k).suffix.lower() not in TYPES]
    if unknown:
        raise InputError(f"{dist / unknown[0]} has no known Content-Type; add it or remove it")
    return files


def _order(key: str) -> tuple[int, str]:
    return (LAST.index(key) + 1 if key in LAST else 0, key)


def plan(files: Mapping[str, bytes], remote: Mapping[str, Remote], config: bytes) -> list[Action]:
    local = {**files, "config.json": config}
    actions = []
    for key in sorted(local, key=_order):
        body, cc, ct = local[key], cache_control(key), content_type(key)
        have = remote.get(key)
        same = have == Remote(hashlib.md5(body, usedforsecurity=False).hexdigest(), cc, ct)
        actions.append(Action("skip" if same else "put", key, body, cc, ct))
    actions += [Action("delete", key) for key in sorted(set(remote) - set(local))]
    return actions


def list_remote(client: Any, bucket: str, keys: Sequence[str]) -> dict[str, Remote]:
    found: dict[str, Remote] = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for item in page.get("Contents", []):
            found[item["Key"]] = Remote(item["ETag"].strip('"'))
    for key in keys:
        if key in found:
            head = client.head_object(Bucket=bucket, Key=key)
            found[key] = Remote(found[key].etag, head.get("CacheControl"), head.get("ContentType"))
    return found


def invalidation_args(distribution_id: str, reference: str) -> dict[str, Any]:
    return {
        "DistributionId": distribution_id,
        "InvalidationBatch": {
            "Paths": {"Quantity": len(INVALIDATE), "Items": list(INVALIDATE)},
            "CallerReference": reference,
        },
    }


def put(client: Any, bucket: str, action: Action) -> None:
    digest = base64.b64encode(hashlib.sha256(action.body).digest()).decode()
    client.put_object(
        Bucket=bucket,
        Key=action.key,
        Body=action.body,
        CacheControl=action.cache_control,
        ContentType=action.content_type,
        ChecksumAlgorithm="SHA256",
        ChecksumSHA256=digest,
    )


def describe(action: Action) -> str:
    if action.kind == "delete":
        return f"delete {action.key}"
    detail = f"{action.content_type}, {action.cache_control}"
    return f"{action.kind} {action.key} ({detail})"


def failure(error: Exception) -> str:
    code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
    return f"{type(error).__name__} {code}" if code else type(error).__name__


def apply(client: Any, bucket: str, actions: Sequence[Action]) -> int:
    """Runs the actions in order and returns how many succeeded before the first failure."""
    for done, action in enumerate(actions):
        print(describe(action))
        try:
            if action.kind == "put":
                put(client, bucket, action)
            else:
                client.delete_object(Bucket=bucket, Key=action.key)
        except Exception as error:
            print(f"failed {action.key}: {failure(error)}", file=sys.stderr)
            return done
    return len(actions)


def make_s3_client(endpoint: str | None) -> Any:
    if endpoint:
        return s3_client(endpoint)
    options: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
    config = Config(
        connect_timeout=2,
        read_timeout=10,
        retries={"max_attempts": 2, "mode": "standard"},
        signature_version="s3v4",
        **options,
    )
    return boto3.session.Session().client("s3", config=config)


def invalidate(distribution_id: str) -> None:
    options: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
    client = boto3.client("cloudfront", config=Config(**options))
    client.create_invalidation(**invalidation_args(distribution_id, f"dashboard-{time.time_ns()}"))
    print("invalidated " + " ".join(INVALIDATE))


def refuse_ambient_endpoints(environ: Mapping[str, str]) -> None:
    for name in sorted(environ):
        if name == "AWS_ENDPOINT_URL" or name.startswith("AWS_ENDPOINT_URL_"):
            raise InputError(f"{name} is set; unset it, the deploy takes no endpoint from it")


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish the built dashboard to its bucket.")
    parser.add_argument("--outputs", type=Path, required=True, help="saved `tofu output -json`")
    parser.add_argument("--dist", type=Path, default=Path("dashboard/dist"))
    parser.add_argument("--prune", action="store_true", help="delete remote objects not built")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    parser.add_argument("--no-invalidate", action="store_true")
    return parser.parse_args(argv)


def report(note: str, puts: int, skipped: int, deletes: int, code: int) -> int:
    print(f"{note}{puts} put, {skipped} skipped, {deletes} deleted")
    return code


def run(args: argparse.Namespace) -> int:
    refuse_ambient_endpoints(os.environ)
    outputs = read_outputs(args.outputs)
    config = build_config(outputs)
    files = read_dist(args.dist)
    endpoint = endpoint_override(os.environ, S3_ENDPOINT)
    client, bucket = make_s3_client(endpoint), outputs["dashboard_bucket"]
    actions = plan(files, list_remote(client, bucket, [*files, "config.json"]), config)
    puts = [a for a in actions if a.kind == "put"]
    deletes = [a for a in actions if a.kind == "delete" and args.prune]
    skipped = sum(a.kind == "skip" for a in actions)
    if args.dry_run:
        for action in (a for a in actions if a.kind != "delete" or args.prune):
            print(describe(action))
        return report("dry run, nothing changed: ", len(puts), skipped, len(deletes), 0)
    landed = apply(client, bucket, puts)
    if landed < len(puts):
        return report("", landed, skipped, 0, 1)
    if not args.no_invalidate and endpoint is None:
        try:
            invalidate(outputs["dashboard_distribution_id"])
        except Exception as error:
            print(f"uploads landed, invalidation failed: {failure(error)}", file=sys.stderr)
            return report("", landed, skipped, 0, 1)
    removed = apply(client, bucket, deletes)
    return report("", landed, skipped, removed, 0 if removed == len(deletes) else 1)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse(argv))
    except (InputError, StoreError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    except ParamValidationError:
        print("the AWS client refused a value from the outputs as malformed", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"deploy failed: {failure(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
