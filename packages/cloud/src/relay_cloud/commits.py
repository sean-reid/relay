"""The commit each Lambda package was built from, kept in `settings/commits.json` in the state
bucket as a map from a package's CodeSha256 to the commit.

The hash names the code, so an entry can never claim more than was built: code that came from
somewhere else, such as a CI deploy, is not in the file and reads as an unknown commit. `up` and
`update` add their two packages before they deploy them. Nothing is published to make a record. A
missing or damaged file reads as no records at all, never as an error.
"""

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import ancestry, lambdas, sentences
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory, parse
from relay_cloud.parts import FUNCTIONS, Part
from relay_cloud.source import Source
from relay_domain.commandline import from_checkout

KEY = "settings/commits.json"
KEEP = 50
SHA = re.compile(r"^[0-9a-f]{40}$")
CONFLICTS = ("PreconditionFailed", "ConditionalRequestConflict", "NoSuchKey", "412", "409", "404")


def function_names(inventory: Inventory) -> dict[str, str]:
    """The function name of each part, from the state. A part the state lacks is left out."""
    found = {}
    for part in FUNCTIONS:
        name = inventory.attribute("aws_lambda_function", part.resource, "function_name")
        if name:
            found[part.resource] = name
    return found


MISSING = ("NoSuchKey", "404", "NotFound")


def _read(s3: Any, bucket: str, account: str) -> tuple[list[dict[str, str]], str | None, bool]:
    """The entries, oldest first, the file's ETag and whether the file is damaged. Only a missing
    file means no records; a file that cannot be read stops the command."""
    try:
        reply = s3.get_object(Bucket=bucket, Key=KEY, ExpectedBucketOwner=account)
        etag = str(reply.get("ETag") or "") or None
        raw = reply["Body"].read()
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in MISSING:
            return [], None, False
        raise _unreadable(bucket) from None
    except (BotoCoreError, KeyError):
        raise _unreadable(bucket) from None
    try:
        document = json.loads(raw)
    except ValueError:
        return [], etag, True
    entries = document.get("entries") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return [], etag, True
    good = [
        {key: str(e[key]) for key in ("sha", "commit", "at", "version") if e.get(key)}
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("sha"), str) and SHA.match(str(e.get("commit")))
    ]
    return good, etag, len(good) != len(entries)


def _unreadable(bucket: str) -> CloudError:
    return CloudError(
        f"I couldn't read {KEY} from {bucket}, where I note which commit each package was built "
        "from. I changed nothing. Check the profile's S3 access and run the command again."
    )


def load(connection: Connection, bucket: str, account: str) -> dict[str, str]:
    """CodeSha256 to commit, for every package that was recorded."""
    entries, _, _ = _read(connection.client("s3"), bucket, account)
    return {e["sha"]: e["commit"] for e in entries}


def versions(connection: Connection, bucket: str, account: str) -> dict[str, str]:
    """Commit to relay version, for every commit a deploy noted one for."""
    entries, _, _ = _read(connection.client("s3"), bucket, account)
    return {e["commit"]: e["version"] for e in entries if "version" in e}


def _newer(source: Source, env: Mapping[str, str], held: str, new: str) -> bool:
    """Whether `new` is a descendant of `held`, which is all this source can tell."""
    return source.relation(env, held, new) == ancestry.NEWER


def _merge(
    entries: list[dict[str, str]],
    built: Mapping[str, str],
    live: set[str],
    newer: Any,
    now: datetime,
    version: str | None = None,
) -> list[dict[str, str]]:
    kept = {e["sha"]: e for e in entries}
    for sha, commit in built.items():
        held = kept.get(sha)
        if held is not None:
            if held["commit"] == commit:
                if version is None or "version" in held:
                    continue
            elif not newer(held["commit"], commit):
                continue
        kept.pop(sha, None)
        kept[sha] = {"sha": sha, "commit": commit, "at": f"{now:%Y-%m-%dT%H:%M:%SZ}"}
        if version:
            kept[sha]["version"] = version
    ordered = list(kept.values())
    while len(ordered) > KEEP:
        drop = next((e for e in ordered if e["sha"] not in live and e["sha"] not in built), None)
        if drop is None:
            break
        ordered.remove(drop)
    return ordered


def add(
    connection: Connection,
    bucket: str,
    account: str,
    built: Mapping[str, str],
    *,
    source: Source,
    env: Mapping[str, str],
    live: set[str] | None = None,
) -> bool:
    """Records that these packages (CodeSha256 to commit) were built from these commits. The write
    is conditional on the file's ETag and tried once more after a conflict. An entry for the same
    code keeps the newer commit this source can tell. The file keeps its last 50 entries and
    never drops a package that `live` names or that is being added. A damaged file is replaced
    under its own ETag, and the result is True then."""
    s3 = connection.client("s3")
    for attempt in range(2):
        entries, etag, damaged = _read(s3, bucket, account)
        merged = _merge(
            entries,
            built,
            live or set(),
            lambda held, new: _newer(source, env, held, new),
            datetime.now(UTC),
            source.version(env),
        )
        if merged == entries and not damaged:
            return False
        body = json.dumps({"format": 1, "entries": merged}, indent=2).encode() + b"\n"
        options: dict[str, Any] = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            s3.put_object(
                Bucket=bucket,
                Key=KEY,
                Body=body,
                ContentType="application/json",
                ExpectedBucketOwner=account,
                **options,
            )
        except ClientError as error:
            if attempt == 0 and error.response.get("Error", {}).get("Code") in CONFLICTS:
                continue
            raise _failed(bucket) from None
        except BotoCoreError:
            raise _failed(bucket) from None
        return damaged
    raise _failed(bucket)


def _failed(bucket: str) -> CloudError:
    return CloudError(
        f"I couldn't write {KEY} to {bucket}, where I note which commit each package was built "
        "from."
    )


def recorded(
    connection: Connection, bucket: str, account: str, names: Mapping[str, str]
) -> dict[str, str | None]:
    """The commit each function's live code was built from, by the same keys as `names` (the
    part's resource: broker, lifecycle, notify, api). None where the code is not in the file, and
    for a function or alias that is not there yet."""
    known = load(connection, bucket, account)
    lam = connection.client("lambda")
    found: dict[str, str | None] = {}
    for key, function in names.items():
        served = lambdas.served_or_none(lam, function)
        found[key] = known.get(served.sha) if served else None
    return found


DAMAGED_LINE = f"{KEY} was damaged, so I replaced it with a new one."


def is_current(served_sha: str, built_sha: str, record: str | None, head: str) -> bool:
    """Whether a function runs the source's commit: its code is this build's, or the file says
    that code was built from this commit, which holds when another machine built the same commit
    into other bytes."""
    return served_sha == built_sha or record == head


def unfinished(connection: Connection, names: Mapping[str, str]) -> list[str]:
    """The functions that are in the state but have no live alias yet, as an install that was
    cut short leaves them."""
    lam = connection.client("lambda")
    return [name for name in names.values() if lambdas.served_or_none(lam, name) is None]


def behind(
    connection: Connection,
    bucket: str,
    account: str,
    names: Mapping[str, str],
    packages: Mapping[str, Path],
    head: str,
) -> list[Part]:
    """The functions that are there and run another commit than the source's, in update's order."""
    records = recorded(connection, bucket, account, names)
    lam = connection.client("lambda")
    late = []
    for part in FUNCTIONS:
        if part.resource not in names:
            continue
        served = lambdas.served_or_none(lam, names[part.resource])
        if served is None:
            continue
        built = lambdas.package_sha(packages[part.package])
        if not is_current(served.sha, built, records[part.resource], head):
            late.append(part)
    return late


def late_in_state(
    connection: Connection,
    bucket: str,
    account: str,
    state: str,
    packages: Mapping[str, Path],
    head: str,
    tainted: list[str],
) -> list[Part]:
    """The functions an install's state holds that run another commit than the source's. An
    install that an earlier run left unfinished is not compared: `up` has to finish it first."""
    if tainted:
        return []
    names = function_names(parse(state))
    if unfinished(connection, names):
        return []
    return behind(connection, bucket, account, names, packages, head)


def package_hashes(packages: Mapping[str, Path], head: str) -> dict[str, str]:
    """CodeSha256 to commit for each built package."""
    return {lambdas.package_sha(path): head for path in packages.values()}


def _say(late: list[Part], head: str) -> str:
    names = [p.label if p.resource == "api" else p.label.lower() for p in late]
    who = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{who} {'runs' if len(names) == 1 else 'run'} another commit than {head[:12]}"


def say_late(late: list[Part], head: str, url: str) -> str:
    return (
        f"relay is set up at {url}, but the {_say(late, head)}, which is the commit "
        f"{sentences.here(start=True)} is at. I changed nothing. Run `{from_checkout('cloud update')}` to bring every part "
        "to it."
    )


def note_late(late: list[Part], head: str) -> str:
    return (
        f"The {_say(late, head)}. `up` leaves it as it is. When it is done, run "
        f"`{from_checkout('cloud update')}` to bring every part to this commit."
    )


def refuse_adding_a_worker(late: list[Part], head: str) -> CloudError:
    return CloudError(
        f"This install's {_say(late, head)}, which is the commit {sentences.here()} is at, and `up` "
        "would add the worker and the functions around it at that commit. They would meet "
        "code that does not know what they know. I changed nothing. Run "
        f"`{from_checkout('cloud update')}` first, then run `{from_checkout('cloud up')}` again."
    )
