"""The relay-cloud command with a stand-in endpoint, for the tests. Nothing ships this file.

    python stand_in_main.py ENDPOINT STOP_AFTER|- up [--email ...] [--region ...]

It runs the same `run_command` as the installed script, with a StandIn that only accepts a
loopback address, and it works on the checkout it sits in, uncommitted changes allowed.
"""

import os
import sys
from pathlib import Path

import typer

from relay_cloud.github_step import AppOptions
from relay_cloud.main import run_command
from relay_cloud.standin import StandIn, StoppedForTestError
from relay_cloud.steps import Options


def main(argv: list[str]) -> int:
    endpoint, stop, _command, *rest = argv
    app = typer.Typer()

    @app.command()
    def up(
        profile: str | None = None,
        region: str | None = None,
        email: str | None = None,
        name_prefix: str = "relay",
        month_limit_usd: str | None = None,
        provider_key_env: str | None = None,
        replace_provider_key: bool = False,
        github_app: str | None = None,
        github_organization: str | None = None,
        github_personal: bool = False,
        github_app_name: str | None = None,
        github_app_id: str | None = None,
        github_app_key_file: str | None = None,
        github_allow: str | None = None,
        replace_github_app: bool = False,
    ) -> None:
        stand_in = StandIn(
            endpoint,
            None if stop == "-" else stop,
            allow_dirty_checkout=True,
            reuse_build=os.environ.get("RELAY_TEST_REUSE_BUILD") == "1",
            github=os.environ.get("RELAY_TEST_GITHUB"),
            app_github=os.environ.get("RELAY_TEST_APP_GITHUB"),
            health_url=os.environ.get("RELAY_TEST_HEALTH"),
            beat_wait_seconds=float(os.environ.get("RELAY_TEST_BEAT_WAIT", "0")) or None,
            beat_poll_seconds=float(os.environ.get("RELAY_TEST_BEAT_POLL", "0")) or None,
        )
        try:
            code = run_command(
                Options(
                    profile,
                    region,
                    email,
                    name_prefix,
                    month_limit_usd,
                    provider_key_env or os.environ.get("RELAY_TEST_KEY_ENV"),
                    replace_provider_key,
                    AppOptions(
                        github_app or os.environ.get("RELAY_TEST_GITHUB_APP"),
                        github_organization,
                        github_personal,
                        github_app_name,
                        github_app_id,
                        Path(github_app_key_file) if github_app_key_file else None,
                        github_allow,
                        replace_github_app,
                    ),
                ),
                stand_in,
            )
        except StoppedForTestError as reached:
            print(f"stopped after {reached}", file=sys.stderr)
            code = 3
        raise typer.Exit(code)

    return int(app(rest, standalone_mode=False) or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
