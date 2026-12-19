"""What the tests of a retry after a failed run share."""

from domain_world import ARGS as UP_ARGS
from domain_world import clean
from update_support import (
    ARGS,
    LIFECYCLE,
    Installed,
    drift,
    limit_applied,
    update,
)

from stand_in_world import Terminal, run_with_yes


def up(i: Installed, *flags: str) -> tuple[int, str]:
    done = run_with_yes(i.sandbox, [*UP_ARGS, *flags])
    return done.code, clean(done.output)


def fail(i: Installed, run: str, *flags: str) -> None:
    """A run that is cut after the screen: something changes behind the install's back before
    the yes, so the plan is not the one confirmed and nothing is applied."""
    lam = i.moto.client("lambda")
    held = lam.get_function_configuration(FunctionName=LIFECYCLE)["Environment"]
    args = [*UP_ARGS, *flags] if run == "up" else [*ARGS, *flags]
    terminal = Terminal(i.sandbox, args, command=run)
    terminal.wait_for("Type yes to go ahead")
    drift(i.moto)
    terminal.send("yes")
    done = terminal.finish()
    lam.update_function_configuration(FunctionName=LIFECYCLE, Environment=held)
    assert done.code == 1, clean(done.output)[-3000:]
    assert "is not the one you said yes to" in done.output
    assert limit_applied(i) == "10"


def go(i: Installed, run: str, *flags: str) -> tuple[str, str]:
    """The screen before the yes and the whole output of a run that ends well."""
    if run == "up":
        code, out = up(i, *flags)
    else:
        done = update(i, *flags)
        code, out = done.code, clean(done.output)
    assert code == 0, out[-3000:]
    return out.split("Type yes")[0], out
