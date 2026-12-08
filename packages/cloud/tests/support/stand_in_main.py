"""The relay-cloud command with a stand-in endpoint, for the tests. Nothing ships this file.

    python stand_in_main.py ENDPOINT STOP_AFTER|- up|status|down|update [--email ...] [--region ...]

It runs the same `run_command` as the installed script, with a StandIn that only accepts a
loopback address, and it works on the checkout it sits in, uncommitted changes allowed.
"""

import os
import sys
from collections.abc import Callable
from pathlib import Path

import typer

from relay_cloud.down import DownOptions
from relay_cloud.github_step import AppOptions
from relay_cloud.main import run_command, run_down, run_status, run_update
from relay_cloud.standin import StandIn, StoppedForTestError
from relay_cloud.status import StatusOptions
from relay_cloud.steps import Options
from relay_cloud.update import Options as UpdateOptions


def main(argv: list[str]) -> int:
    endpoint, stop, command, *rest = argv
    app = typer.Typer()

    def stand_in() -> StandIn:
        return StandIn(
            endpoint,
            None if stop == "-" else stop,
            allow_dirty_checkout=True,
            reuse_build=os.environ.get("RELAY_TEST_REUSE_BUILD") == "1",
            github=os.environ.get("RELAY_TEST_GITHUB"),
            app_github=os.environ.get("RELAY_TEST_APP_GITHUB"),
            health_url=os.environ.get("RELAY_TEST_HEALTH"),
            api_url=os.environ.get("RELAY_TEST_API"),
            beat_wait_seconds=float(os.environ.get("RELAY_TEST_BEAT_WAIT", "0")) or None,
            beat_poll_seconds=float(os.environ.get("RELAY_TEST_BEAT_POLL", "0")) or None,
        )

    def stopped(call: Callable[[], int]) -> None:
        try:
            code = call()
        except StoppedForTestError as reached:
            print(f"stopped after {reached}", file=sys.stderr)
            code = 3
        raise typer.Exit(code)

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
        options = Options(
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
        )
        stopped(lambda: run_command(options, stand_in()))

    @app.command()
    def status(
        profile: str | None = None, region: str | None = None, name_prefix: str = "relay"
    ) -> None:
        options = StatusOptions(profile, region, name_prefix)
        stopped(lambda: run_status(options, stand_in()))

    @app.command()
    def down(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        confirm_account: str | None = None,
        cancel: bool = False,
        keep_github_app: bool = False,
    ) -> None:
        options = DownOptions(
            profile, region, name_prefix, confirm_account, cancel, keep_github_app
        )
        stopped(lambda: run_down(options, stand_in()))

    @app.command()
    def update(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        allow_older: bool = False,
    ) -> None:
        options = UpdateOptions(profile, region, name_prefix, allow_older)
        stopped(lambda: run_update(options, stand_in()))

    return int(app([command, *rest], standalone_mode=False) or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
