"""The handoff skill: where this install keeps it, and copies in an agent's skills folder."""

import os
import shutil
import tempfile
from importlib import resources
from pathlib import Path
from typing import Annotated

import typer

from relay_domain.installed import version_of

NAME = "handoff"
# Names the relay version that wrote a copy. A folder without it is somebody else's.
MARKER = ".relay-skill"
SKILLS = Path(".claude") / "skills"

app = typer.Typer(no_args_is_help=True, help="Install the handoff skill for your coding agent.")


def skill_dir() -> Path:
    """The skill: inside the package in a wheel, at the repository root in a checkout."""
    packed = resources.files("relay_cli") / "_skills" / NAME
    if isinstance(packed, Path) and packed.is_dir():
        return packed
    return Path(__file__).resolve().parents[4] / "skills" / NAME


class InstallError(Exception):
    pass


def install(folder: Path, link: bool = False, force: bool = False) -> Path:
    """Put the skill in FOLDER/handoff, as a copy or a link, and return that path."""
    source = skill_dir().resolve()
    target = folder / NAME
    if target.is_symlink():
        if link and target.resolve() == source:
            return target
        if not force:
            raise InstallError(f"{target} is a link I didn't write; pass --force to replace it")
    elif target.exists():
        real = target.resolve()
        if real == source or real in source.parents or source in real.parents:
            raise InstallError(
                f"{target} is relay's own copy of the skill; install it somewhere else"
            )
        if not force and not (target / MARKER).is_file():
            raise InstallError(
                f"{target} is there and I didn't write it; pass --force to replace it"
            )
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=f".{NAME}-") as scratch:
        made = Path(scratch) / NAME
        if link:
            made.symlink_to(source, target_is_directory=True)
        else:
            shutil.copytree(source, made, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
            (made / MARKER).write_text(f"{version_of('relay-cli')}\n", encoding="utf-8")
        # A folder can't be renamed over a link or a file, nor over a folder with files in it.
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        os.replace(made, target)
    return target


def _release(text: str) -> tuple[int, ...] | None:
    parts = text.strip().split(".")
    return tuple(map(int, parts)) if all(part.isdecimal() for part in parts) else None


def stale(cwd: Path, home: Path) -> list[str]:
    """A warning for each installed copy, the user's and the project's, older than this relay."""
    running = version_of("relay-cli")
    try:
        project = next(
            (d for d in (cwd, *cwd.parents) if (d / SKILLS / NAME / MARKER).is_file()), None
        )
    except OSError:
        project = None
    places = [(home, "")]
    if project is not None and project != home:
        places.append((project, " --project"))
    found = []
    for root, flag in places:
        try:
            installed = (root / SKILLS / NAME / MARKER).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        old, new = _release(installed), _release(running)
        if old is not None and new is not None and old < new:
            found.append(
                f"the handoff skill in {root / SKILLS} is from relay {installed} and this is "
                f"{running}; run `relay skill install{flag}` to update it"
            )
    return found


def _project_root(cwd: Path) -> Path:
    return next((d for d in (cwd, *cwd.parents) if (d / ".git").exists()), cwd)


@app.command("install")
def install_command(
    project: Annotated[
        bool, typer.Option("--project", help="Install into this repository's .claude/skills.")
    ] = False,
    folder: Annotated[
        Path | None,
        typer.Option(
            "--dir", help="The agent's skills folder. Without it, ~/.claude/skills is used."
        ),
    ] = None,
    link: Annotated[
        bool,
        typer.Option("--link", help="Link to this relay's copy of the skill instead of copying."),
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Replace a folder or link that I didn't write.")
    ] = False,
) -> None:
    """Put the handoff skill where your coding agent looks for skills."""
    if project and folder is not None:
        raise typer.BadParameter("pass --project or --dir, not both")
    if folder is None:
        folder = (_project_root(Path.cwd()) if project else Path.home()) / SKILLS
    try:
        target = install(folder.expanduser(), link, force)
    except (InstallError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"{'linked' if link else 'installed'} the handoff skill at {target}")


@app.command("path")
def path_command() -> None:
    """Print the folder this relay keeps the handoff skill in."""
    typer.echo(skill_dir())
