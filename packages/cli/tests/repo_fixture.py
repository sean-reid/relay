import contextlib
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

FIXTURE_EMAIL = "fixture@example.invalid"
OWNERS = (FIXTURE_EMAIL,)


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def write(self, path: str, content: str | bytes) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)

    def commit(self, message: str) -> str:
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", message)
        return self.git("rev-parse", "HEAD")

    def snapshot(self) -> tuple[str, str, str]:
        """Branch tip, index, and working tree state, to prove a command left them alone."""
        return (
            self.git("rev-parse", "HEAD"),
            self.git("status", "--porcelain=v1", "--untracked-files=all"),
            self.git("write-tree"),
        )


@contextlib.contextmanager
def isolated_git(home: Path) -> Iterator[None]:
    """Give temporary repositories their own identity and no user or system config."""
    saved = dict(os.environ)
    os.environ.update(
        HOME=str(home),
        GIT_SSH_COMMAND="false",
        GIT_CONFIG_GLOBAL=str(home / "gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="4",
        GIT_CONFIG_KEY_0="user.name",
        GIT_CONFIG_VALUE_0="Fixture Author",
        GIT_CONFIG_KEY_1="user.email",
        GIT_CONFIG_VALUE_1=FIXTURE_EMAIL,
        GIT_CONFIG_KEY_2="init.defaultBranch",
        GIT_CONFIG_VALUE_2="main",
        GIT_CONFIG_KEY_3="protocol.file.allow",
        GIT_CONFIG_VALUE_3="always",
    )
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
