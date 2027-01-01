"""The one line that runs `finish` on what the owner's stack printed. From a checkout it runs
there, where `uv run` finds the project, and it points the stack's program at the stack's folder,
so it is the same wherever the command is named: `module`'s closing text, the block's comment,
`--help`, and what `finish` says when it was given no outputs."""

import shlex

from relay_domain.commandline import from_checkout

PLACE = "PATH_TO_YOUR_STACK"
DEFAULT_PREFIX = "relay"


def command(
    *,
    profile: str | None = None,
    region: str | None = None,
    prefix: str = DEFAULT_PREFIX,
    program: str = "terraform",
    subcommand: str = "finish",
) -> str:
    flags = []
    if profile:
        flags += ["--profile", profile]
    if region:
        flags += ["--region", region]
    if prefix != DEFAULT_PREFIX:
        flags += ["--name-prefix", prefix]
    tail = "".join(f" {shlex.quote(flag)}" for flag in flags)
    typed = {
        "finish": from_checkout("cloud finish"),
        "down": from_checkout("cloud down"),
        "update": from_checkout("cloud update"),
    }[subcommand]
    return f"{program} -chdir={PLACE} output -json relay | {typed} --outputs -{tail}"
