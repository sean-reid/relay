"""The last lines of `up` and `finish`: what the owner does next, in order."""

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay_cli import config as cli_config
from relay_cli.auth import STOPS, AuthConfig, login_state
from relay_cli.tokenstore import FileStore
from relay_cloud import envfile, sentences
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_domain.commandline import from_checkout

LOGIN = from_checkout("login")


def signed_in(run: Run, outputs: Mapping[str, Any]) -> bool:
    """True when this computer holds a login for this install's CLI client. Nothing is sent."""
    try:
        text = outputs["cli_env"]["value"]
        found = cli_config.CliConfig.from_values(cli_config.parse(text, Path("cli_env")))
        auth = AuthConfig.create(found.auth_url, found.client_id, found.scopes, found.issuer)
        directory = run.environ.get("RELAY_AUTH_DIR")
        store = FileStore(Path(directory) if directory else run.base / "auth")
        return login_state(auth, store, datetime.now(UTC))[0] != STOPS
    except Exception:  # the install is finished, and a hint must not fail it
        return False


def _beside(run: Run, outputs: Mapping[str, Any]) -> bool:
    try:
        return (
            envfile.outcome(outputs["cli_env"]["value"], run.base, run.env_tag)[1] == envfile.BESIDE
        )
    except Exception:
        return False


def say_next(run: Run, outputs: Mapping[str, Any], *, new_login: bool) -> None:
    needs_login = not signed_in(run, outputs)
    if not new_login and not needs_login:
        return
    say("")
    if new_login:
        say("First, sign in at the dashboard and set your password.")
    if needs_login:
        lead = "Then run" if new_login else "Run"
        if _beside(run, outputs):
            lead = "Then, after the cp above, run" if new_login else "After the cp above, run"
        say(
            f"{lead} `{LOGIN}`{sentences.in_this_folder()} so this computer can submit work. It opens your browser."
        )
    if new_login:
        say("Then run /handoff in a project.")
