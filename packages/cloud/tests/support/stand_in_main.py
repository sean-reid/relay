"""The relay-cloud command with a stand-in endpoint, for the tests. Nothing ships this file.

    python stand_in_main.py ENDPOINT STOP_AFTER|- up [--email ...] [--region ...]

It runs the same `run_command` as the installed script, with a StandIn that only accepts a
loopback address, and it works on the checkout it sits in, uncommitted changes allowed.
"""

import os
import sys

import typer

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
    ) -> None:
        stand_in = StandIn(
            endpoint,
            None if stop == "-" else stop,
            allow_dirty_checkout=True,
            reuse_build=os.environ.get("RELAY_TEST_REUSE_BUILD") == "1",
        )
        try:
            code = run_command(
                Options(profile, region, email, name_prefix, month_limit_usd), stand_in
            )
        except StoppedForTestError as reached:
            print(f"stopped after {reached}", file=sys.stderr)
            code = 3
        raise typer.Exit(code)

    return int(app(rest, standalone_mode=False) or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
