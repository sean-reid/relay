import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from relay_cli.prepare import prepare
from relay_domain.bundle import INDEX_FILE, BundleFile, BundleIndex, content_hash
from repo_fixture import Repo

HANDOFFS = Path(__file__).parents[4] / "fixtures" / "handoffs"
Edit = Callable[[dict[str, Any]], None]


def command(check_id: str, *argv: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": check_id,
        "adapter": "command",
        "version": 1,
        "environment": "shell@project",
        "argv": list(argv),
        "timeout_seconds": 30,
    } | fields


def prepared(
    repo: Repo,
    base: str = "local-slice",
    acceptance: Edit | None = None,
    files: dict[str, str] | None = None,
    touch: Callable[[Path], None] | None = None,
) -> Path:
    """A handoff directory made by the real prepare over `repo`, from a fixture handoff.

    `files` are committed to the source first; `acceptance` and `touch` change the fixture
    before prepare reads it.
    """
    for path, text in (files or {}).items():
        repo.write(path, text)
    if files:
        repo.commit("add files")
    directory = repo.root / ".relay" / "handoffs" / "h"
    shutil.copytree(HANDOFFS / base, directory, ignore=shutil.ignore_patterns("script.json"))
    checks_path = directory / "acceptance.json"
    checks = json.loads(checks_path.read_text())
    if acceptance is not None:
        acceptance(checks)
    checks_path.write_text(json.dumps(checks))
    if touch is not None:
        touch(directory)
    (directory / "brief.md").write_text("# Goal\n\nMake the checks pass.\n")
    (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    result = prepare(directory, repo.root)
    assert result.ready, result.problems
    return directory


def replace(checks: dict[str, Any], check_id: str, **fields: Any) -> None:
    for check in checks["checks"]:
        if check["id"] == check_id:
            check.update(fields)
            return
    raise KeyError(check_id)


def digest(directory: Path) -> str:
    """One hash over every path, mode, and byte under `directory`."""
    total = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        total.update(path.relative_to(directory).as_posix().encode())
        total.update(oct(path.lstat().st_mode).encode())
        if path.is_file():
            total.update(path.read_bytes())
    return total.hexdigest()


def reindex(directory: Path) -> None:
    """Rewrite bundle.json to the hashes of the files as they are now."""
    path = directory / INDEX_FILE
    index = BundleIndex.model_validate_json(path.read_text())
    files = tuple(
        BundleFile(
            path=entry.path,
            sha256=hashlib.sha256((directory / entry.path).read_bytes()).hexdigest(),
            size=(directory / entry.path).stat().st_size,
        )
        for entry in index.files
    )
    changed = index.model_copy(update={"files": files, "content_sha256": content_hash(files)})
    path.write_text(changed.model_dump_json(indent=2))
