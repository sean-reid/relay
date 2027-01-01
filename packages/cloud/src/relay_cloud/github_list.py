"""The token function's own list of repositories: /relay/config/broker_repositories.

The list bounds what a broken worker machine could reach, so the owner chooses what goes in it.
Entries already there are kept as they are and none is ever removed.
"""

from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import TypeAdapter, ValidationError

from relay_cloud import prompts
from relay_cloud.errors import CloudError
from relay_cloud.github_types import Request, Tools, again
from relay_cloud.prompts import say
from relay_domain.identifiers import Repository

PARAMETER = "/relay/config/broker_repositories"
MAX_BYTES = 4096
_REPOSITORY = TypeAdapter(Repository)


@dataclass(frozen=True)
class Listed:
    value: str
    version: int
    entries: tuple[str, ...]


def valid(name: str) -> bool:
    try:
        _REPOSITORY.validate_python(name)
    except ValidationError:
        return False
    return True


def read(ssm: Any) -> Listed | None:
    """The list as stored, or None when the parameter does not exist."""
    try:
        reply = ssm.get_parameter(Name=PARAMETER)["Parameter"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise CloudError(f"Parameter Store would not let me read {PARAMETER}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach Parameter Store to read {PARAMETER}.") from None
    value = str(reply["Value"])
    entries = tuple(part.strip() for part in value.split(",") if part.strip())
    return Listed(value, int(reply.get("Version", 0)), entries)


def _joined(entries: tuple[str, ...]) -> str:
    return ",".join(entries) if entries else ","


def add(ssm: Any, seen: Listed, names: list[str]) -> Listed:
    """Appends `names` to the list `seen`. The list is read again just before the write and the
    write is refused if it changed. Parameter Store has no conditional write, so a change in the
    moment between that read and the write is not caught."""
    fresh = [name for name in names if name not in seen.entries]
    bad = [name for name in fresh if not valid(name)]
    if bad:
        raise CloudError(f"{', '.join(bad)} is not an owner/name repository. I changed nothing.")
    entries = (*seen.entries, *fresh)
    value = _joined(entries)
    if len(value.encode()) > MAX_BYTES:
        raise CloudError(
            f"The list would be {len(value.encode())} bytes and Parameter Store holds {MAX_BYTES}. "
            "I changed nothing. Add fewer repositories."
        )
    now = read(ssm)
    if now is None or (now.value, now.version) != (seen.value, seen.version):
        raise CloudError(
            f"{PARAMETER} changed while you were choosing, so I wrote nothing. Run `{again()}` again."
        )
    try:
        ssm.put_parameter(Name=PARAMETER, Value=value, Type="String", Overwrite=True)
    except (ClientError, BotoCoreError):
        raise CloudError(f"Parameter Store would not take the new {PARAMETER}.") from None
    after = read(ssm)
    if after is None or not set(entries) <= set(after.entries):
        raise CloudError(f"I wrote {PARAMETER} but it does not read back as I wrote it.")
    return after


def _parse(answer: str, candidates: list[str]) -> list[str] | None:
    text = answer.strip()
    if text == "all":
        return list(candidates)
    if text in ("", "none"):
        return []
    names = [part.strip() for part in text.replace(" ", ",").split(",") if part.strip()]
    unknown = [name for name in names if name not in candidates]
    if unknown:
        say(f"  {', '.join(unknown)} is not one of the repositories above.")
        return None
    return names


def named(
    allow: str, installed: list[str], listed: tuple[str, ...], install_at: str, unlisted_from: int
) -> list[str]:
    """The repositories --github-allow names that the list does not hold yet, spelled as GitHub
    spells them. With one the App can't use, none is added. `unlisted_from` is how many of an
    account's repositories were read when there were more, and 0 otherwise."""
    canonical = {name.casefold(): name for name in installed}
    names = [part for part in allow.replace(" ", ",").split(",") if part]
    absent = [name for name in names if name.casefold() not in canonical]
    if absent:
        past = f", or it is past the first {unlisted_from} I read" if unlisted_from else ""
        raise CloudError(
            f"The App can't use {', '.join(absent)}, so I added nothing to relay's list. Either "
            f"it is not installed there, or the installation is suspended or lacks a permission "
            f"relay needs{past}. Check it in GitHub's settings ({install_at}), then run "
            f"`{again()}` with --github-allow again."
        )
    found = list(dict.fromkeys(canonical[name.casefold()] for name in names))
    already = [name for name in found if name in listed]
    if already:
        are = "is" if len(already) == 1 else "are"
        say(f"{', '.join(already)} {are} already in relay's list.")
    return [name for name in found if name not in listed]


def choose(candidates: list[str], request: Request, tools: Tools, *, everything: bool) -> list[str]:
    """Which of the installed repositories not yet listed to allow."""
    if request.allow is not None:
        return _parse(request.allow, candidates) or []
    suggestion = [name for name in request.wanted if name in candidates]
    say("")
    say("The App is installed on these repositories, which relay may not use yet:")
    say("  " + ", ".join(candidates))
    if everything:
        say("The App is installed on every repository you own. Add only the ones you need.")
    say(
        "relay can push branches and open pull requests only in the repositories you allow. Protect "
        "their main branches on GitHub, so nothing gets in without you."
    )
    if not prompts.interactive():
        say("There is no terminal, so I added none.")
        return []
    default = ",".join(suggestion) or "none"
    while True:
        answer = tools.read(
            f"Allow which? Type all, none, or names separated by commas [{default}]: "
        ).strip()
        picked = _parse(answer or default, candidates)
        if picked is not None:
            return picked
