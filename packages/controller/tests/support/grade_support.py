import sys
from collections.abc import Mapping
from pathlib import Path

from repo_fixture import Repo

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
PYTEST = (sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests")
OLD_TEST = "from calc import add\n\n\ndef test_old():\n    assert add(0, 0) == 0\n"
BASE = {"calc/__init__.py": BUGGY, "tests/test_old.py": OLD_TEST}

Files = dict[str, str | None]


def history(
    root: Path, head: Mapping[str, str | None], base: Mapping[str, str | None] | None = None
) -> tuple[Repo, str, str]:
    """A repository whose `main` holds `base` and whose `feat` branch applies `head` to it, where
    None deletes a file, as two real commits. Returns the repository, `main` and `feat`."""
    repo = Repo(root)
    root.mkdir(parents=True)
    repo.git("init", "--quiet", "--initial-branch", "main")
    for path, text in {**BASE, **(base or {})}.items():
        repo.write(path, text or "")
    first = repo.commit("base")
    repo.git("checkout", "--quiet", "-b", "feat")
    for path, text in head.items():
        if text is None:
            (root / path).unlink()
        else:
            repo.write(path, text)
    return repo, first, repo.commit("head")
