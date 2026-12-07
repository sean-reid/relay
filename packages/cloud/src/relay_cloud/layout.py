"""Where the command keeps its files: ~/.relay/cloud/<account>-<region>-<prefix>/, private to the owner."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600


def home_directory() -> Path:
    return Path.home() / ".relay"


@dataclass(frozen=True)
class Layout:
    root: Path
    plugins: Path

    @classmethod
    def for_target(cls, base: Path, account: str, region: str, prefix: str) -> "Layout":
        cloud = base / "cloud"
        return cls(root=cloud / f"{account}-{region}-{prefix}", plugins=cloud / "plugins")

    def create(self) -> None:
        for path in (self.root.parent.parent, self.root.parent, self.root, self.plugins):
            path.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
        for path in (self.root.parent, self.root, self.plugins):
            path.chmod(DIRECTORY_MODE)

    def directory(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
        return path

    def harden(self) -> None:
        """Directories 0700, plain files 0600. A program (an executable file) keeps its mode."""
        for current, directories, files in os.walk(self.root):
            for name in directories:
                path = Path(current, name)
                if not path.is_symlink():
                    path.chmod(DIRECTORY_MODE)
            for name in files:
                path = Path(current, name)
                if path.is_symlink():
                    continue
                if not path.stat().st_mode & stat.S_IXUSR:
                    path.chmod(FILE_MODE)
