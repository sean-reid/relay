"""What a deploy is built from: a relay checkout, or the files an installed wheel carries. Both
lay them out as the repository does, and every command reads them through here."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from pathlib import Path

from relay_cloud import tools


class Source(ABC):
    # The programs a deploy from this source runs.
    programs: tuple[str, ...]

    def __init__(self, root: Path) -> None:
        self.root = root

    def infra(self, name: str) -> Path:
        return self.root / "infra" / name

    @property
    def scripts(self) -> Path:
        return self.root / "scripts"

    @property
    def dist(self) -> Path:
        return self.root / "dist"

    def require(self, environ: Mapping[str, str], names: Iterable[str] | None = None) -> None:
        """Checks for the programs, then makes the files ready to read."""
        wanted = self.programs if names is None else [n for n in names if n in self.programs]
        tools.require(environ, wanted)
        self.ready()

    def ready(self) -> None:
        return

    @abstractmethod
    def files(self, relative: str, env: Mapping[str, str] | None = None) -> list[Path]:
        """The release's files under a directory, as paths from the root."""

    @abstractmethod
    def head(self, env: Mapping[str, str]) -> str:
        """The commit a deploy from here installs."""

    @abstractmethod
    def require_clean(self, env: Mapping[str, str]) -> None:
        """Refuses files that are not those of the commit."""

    @abstractmethod
    def relation(self, env: Mapping[str, str], installed: str, head: str) -> str:
        """How `head` stands against `installed`, in the words of `ancestry`."""

    def fetch_command(self, env: Mapping[str, str]) -> str | None:
        """How to get commits this source lacks, None when it can't get any."""
        return None

    @abstractmethod
    def module_digest(self, env: Mapping[str, str]) -> str:
        """The module's `module_digest` output, as this source's files give it."""

    @abstractmethod
    def require_published(self, sha: str, api: str) -> None:
        """Refuses a commit the worker machine could not download."""

    @abstractmethod
    def version(self, env: Mapping[str, str]) -> str | None:
        """The relay version noted beside a package built from here."""

    @abstractmethod
    def dashboard(self, env: Mapping[str, str], *, reuse: bool = False) -> Path:
        """The built dashboard's directory."""

    def script_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """The environment of the packaging scripts."""
        return dict(env)
