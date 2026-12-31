"""The channel the owner's settings configure, from the environment and the env file."""

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from relay_controller.channels import DASHBOARD_VARIABLE, Channel, pushover_from_environment
from relay_controller.fan_out import FanOut
from relay_controller.messages import join_link
from relay_controller.ntfy_channel import ntfy_from_environment
from relay_controller.sns_channel import sns_from_environment
from relay_domain.commandline import relay_command
from relay_store import envfile

CHANNEL_HELP = (
    "through every one of Pushover and ntfy that is configured: Pushover when PUSHOVER_API_TOKEN "
    "and PUSHOVER_USER_KEY are set, ntfy when RELAY_NTFY_TOPIC is, with RELAY_NTFY_URL "
    "(default https://ntfy.sh) and RELAY_NTFY_TOKEN. The RELAY_NTFY settings are also read from "
    f"~/.relay/env, or the file RELAY_ENV_FILE names; `{relay_command('notify ntfy')}` makes a topic."
)


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def with_env_file(environ: Mapping[str, str]) -> dict[str, str]:
    """`environ` with the notice settings it lacks taken from the env file.

    Raises `ValueError` for a file that is unsafe or does not parse.
    """
    found = dict(environ)
    named = found.get("RELAY_ENV_FILE")
    try:
        stored = envfile.read(Path(named) if named else envfile.default_path())
    except (OSError, RuntimeError) as error:
        raise envfile.EnvFileError(f"cannot read the env file ({type(error).__name__})") from None
    for key in envfile.NOTIFY_KEYS:
        if not found.get(key) and stored.get(key):
            found[key] = stored[key]
    return found


def channel_from_settings(environ: Mapping[str, str] | None = None) -> Channel | None:
    """The owner's phone as the settings configure it; a bad setting raises `ValueError`.

    The owner topic when `RELAY_NOTICE_TOPIC_ARN` is set, else every one of Pushover and ntfy
    that is configured.
    """
    environ = os.environ if environ is None else environ
    dashboard = environ.get(DASHBOARD_VARIABLE)
    if dashboard:
        join_link(dashboard, "/")
    topic = sns_from_environment(environ)
    if topic is not None:
        return topic
    env = with_env_file(environ)
    sinks: list[tuple[str, Channel]] = []
    if (pushover := pushover_from_environment(env)) is not None:
        sinks.append(("Pushover", pushover))
    if (ntfy := ntfy_from_environment(env)) is not None:
        sinks.append(("ntfy", ntfy))
    if not sinks:
        return None
    return sinks[0][1] if len(sinks) == 1 else FanOut(sinks, _stderr)
