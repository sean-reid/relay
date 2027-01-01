"""The deploy files an installed wheel carries. OpenTofu and the packaging scripts need real
directories, so they are laid out under ~/.relay/cloud/source/, one tree per build. State is
not kept there: it is where a checkout keeps it, in the state bucket and in the install's own
directory under ~/.relay/cloud/."""

import fcntl
import hashlib
import json
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from relay_cloud import ancestry, sentences
from relay_cloud.errors import CloudError
from relay_cloud.layout import DIRECTORY_MODE
from relay_cloud.source import Source
from relay_domain import installed

PROVENANCE = "provenance.json"
MARKER = ".complete"
MODULE = "infra/relay/"


def packed_data() -> Path | None:
    return installed.packed("relay_cloud", "_deploy")


class Installed(Source):
    # The Lambda packages are built with uv, which installed relay.
    programs = ("tofu", "uv")
    installed = True

    def __init__(self, data: Path, base: Path) -> None:
        # The wheel's files are named from the folder that holds its packages.
        self.site = data.parent.parent
        raw = (data / PROVENANCE).read_bytes()
        self.provenance: dict[str, Any] = json.loads(raw)
        self.manifest: dict[str, dict[str, Any]] = self.provenance["files"]
        self.base = base
        self._held: IO[str] | None = None
        name = f"{self.provenance['version']}-{hashlib.sha256(raw).hexdigest()[:12]}"
        super().__init__(base / "cloud" / "source" / name)

    def _intact(self, root: Path) -> bool:
        if not (root / MARKER).is_file():
            return False
        return all(
            (root / path).is_file() and _sha(root / path) == entry["sha256"]
            for path, entry in self.manifest.items()
        )

    def ready(self) -> None:
        """Makes the tree if it is not there whole, and holds it while this process lives, so
        another relay that is upgraded meanwhile leaves it in place."""
        parent = self.root.parent
        for folder in (self.base, parent.parent, parent):
            folder.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
        with _locked(parent / ".lock", fcntl.LOCK_EX):
            if self._held is None:
                self._held = _locked(_use_lock(self.root), fcntl.LOCK_SH)
            if not self._intact(self.root):
                self._make()
            _prune(self.root)

    def _make(self) -> None:
        parent = self.root.parent
        staged = Path(tempfile.mkdtemp(prefix=".making-", dir=parent))
        try:
            self._lay_out(staged)
            shutil.rmtree(self.root, ignore_errors=True)
            staged.rename(self.root)
        finally:
            shutil.rmtree(staged, ignore_errors=True)

    def _lay_out(self, into: Path) -> None:
        for path, entry in self.manifest.items():
            target = into / path
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(self.site / entry["at"], target)
                damaged = _sha(target) != entry["sha256"]
            except OSError:
                damaged = True
            if damaged:
                raise CloudError(
                    f"The installed {sentences.here()} is damaged: {entry['at']} is missing or "
                    "changed. Install it again. I changed nothing."
                )
            target.chmod(entry["mode"])
        (into / MARKER).touch()

    def files(self, relative: str, env: Mapping[str, str] | None = None) -> list[Path]:
        return [Path(p) for p in sorted(self.manifest) if p.startswith(f"{relative}/")]

    def head(self, env: Mapping[str, str]) -> str:
        return str(self.provenance["commit"])

    def require_clean(self, env: Mapping[str, str]) -> None:
        if self.provenance["dirty"]:
            raise CloudError(sentences.DIRTY_BUILD)

    def relation(self, env: Mapping[str, str], installed: str, head: str) -> str:
        """The wheel carries the commits its own commit contains, so anything else is unknown."""
        history = self.provenance["history"]
        have = self.provenance["tags"].get(installed, installed)
        if have == head:
            return ancestry.SAME
        return ancestry.NEWER if have in history else ancestry.UNKNOWN

    def module_digest(self, env: Mapping[str, str]) -> str:
        lines = [
            f"{path.removeprefix(MODULE)} {entry['sha256']}"
            for path, entry in sorted(self.manifest.items())
            if path.startswith(MODULE) and "/" not in (name := path.removeprefix(MODULE))
            if not name.startswith(".")
        ]
        return hashlib.sha256("\n".join(lines).encode()).hexdigest()

    def require_published(self, sha: str, api: str) -> None:
        """Decided when the wheel was built, so an install asks nobody."""
        if not self.provenance["published"]:
            raise CloudError(sentences.unpublished(sha))

    def version(self, env: Mapping[str, str]) -> str | None:
        return str(self.provenance["version"])

    def dashboard(self, env: Mapping[str, str], *, reuse: bool = False) -> Path:
        return self.root / "dashboard" / "dist"

    def script_env(self, env: Mapping[str, str]) -> dict[str, str]:
        return {**env, "PYTHON": sys.executable, "UV_PYTHON": sys.executable}


def _locked(path: Path, how: int) -> IO[str]:
    handle = path.open("a")
    fcntl.flock(handle, how)
    return handle


def _use_lock(tree: Path) -> Path:
    return tree.parent / f".{tree.name}.use"


def _prune(kept: Path) -> None:
    """Removes the trees of other builds that no running command holds."""
    for other in kept.parent.iterdir():
        if other == kept or other.name.startswith("."):
            continue
        try:
            with _locked(_use_lock(other), fcntl.LOCK_EX | fcntl.LOCK_NB):
                shutil.rmtree(other, ignore_errors=True)
        except BlockingIOError:
            continue


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
