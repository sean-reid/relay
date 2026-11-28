"""Arguments and options several agentctl commands take."""

from pathlib import Path
from typing import Annotated

import typer

StoreOption = Annotated[
    Path | None,
    typer.Option(
        "--store",
        envvar="RELAY_STORE",
        help="Directory holding submitted inputs and runs. Defaults to ~/.relay/store.",
    ),
]
RunArgument = Annotated[str, typer.Argument(help="Run id, or the start of one.")]
