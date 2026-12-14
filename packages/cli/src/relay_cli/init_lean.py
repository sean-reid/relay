"""The trusted statement and the four Lean checks a proof task needs, derived from its proof file."""

import hashlib
from pathlib import Path, PurePosixPath
from typing import Any

from relay_cli.init_files import head_paths, tracked_file
from relay_cli.init_spec import PROOF_SUFFIXES, HandoffSpec, TaskSpec
from relay_cli.lean_source import qualified_sorry_theorems, theorem_matches
from relay_domain.acceptance import CheckAdapter
from relay_domain.environments import LEAN
from relay_domain.identifiers import may_write
from relay_domain.lean_imports import (
    LIBRARY_ROOTS,
    MAX_UPSTREAM_FILE_BYTES,
    MAX_UPSTREAM_FILES,
    MAX_UPSTREAM_TOTAL_BYTES,
    RESERVED_ROOTS,
    HeaderError,
    header_imports,
    held_landing,
    is_module,
    module_path,
)
from relay_store.gitio import git

ALLOWED_AXIOMS = ("propext", "Classical.choice", "Quot.sound")


def held_dir(task: TaskSpec) -> str:
    return f"heldout/{task.id}"


def trusted_target(task: TaskSpec) -> str:
    return f"trusted/{PurePosixPath(task.proof_file or '').name}"


def trusted_file(task: TaskSpec) -> str:
    return f"{held_dir(task)}/{trusted_target(task)}"


def proof_statement(repo: Path, task: TaskSpec) -> tuple[bytes | None, str | None]:
    """The proof file at HEAD, or why it cannot be the statement of a proof task."""
    path = task.proof_file or ""
    changed = git(
        repo, "status", "--porcelain=v1", "-z", "--", f":(top,literal){path}", check=False
    )
    if changed.stdout.strip(b"\0"):
        return None, (
            f"task {task.id}: proof file {path} differs from HEAD or is untracked; "
            "commit it first, because the statement init trusts is the one at HEAD"
        )
    blob = tracked_file(repo, path)
    if blob is None:
        return None, f"task {task.id}: proof file {path} is not a regular file at HEAD"
    try:
        names = qualified_sorry_theorems(blob.decode("utf-8"))
    except UnicodeDecodeError:
        return None, f"task {task.id}: proof file {task.proof_file} is not UTF-8 text"
    found = theorem_matches(task.theorem or "", names)
    if not found:
        held = ", ".join(names) if names else "none"
        return None, (
            f"task {task.id}: {task.proof_file} at HEAD has no theorem {task.theorem} left to "
            f"sorry; the public theorems it leaves to sorry are {held}"
        )
    if len(found) > 1:
        return None, (
            f"task {task.id}: {task.theorem} names more than one theorem of {task.proof_file}: "
            f"{', '.join(found)}; name it in full"
        )
    return blob, None


def theorem_of(task: TaskSpec, statement: bytes) -> str:
    """The full name, namespaces included, of the theorem the task names in its statement."""
    (found,) = theorem_matches(
        task.theorem or "", qualified_sorry_theorems(statement.decode("utf-8"))
    )
    return found


def lean_root(paths: frozenset[str], proof_file: str) -> str:
    """The directory, with its trailing slash, that holds the project's lakefile above the proof
    file, deepest first; the repository root, empty, when there is none."""
    parts = proof_file.split("/")[:-1]
    for count in range(len(parts), -1, -1):
        prefix = "/".join(parts[:count]) + "/" if count else ""
        if any(f"{prefix}{name}" in paths for name in ("lakefile.toml", "lakefile.lean")):
            return prefix
    return ""


def _dependencies(spec: HandoffSpec, task: TaskSpec) -> set[str]:
    by_id = {item.id: item for item in spec.tasks}
    found: set[str] = set()
    pending = list(task.depends_on)
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(by_id[current].depends_on if current in by_id else ())
    return found


class _Walk:
    """The project files one proof file imports, found depth first so that each comes after
    the files it imports."""

    def __init__(
        self, repo: Path, spec: HandoffSpec, task: TaskSpec, statements: dict[str, bytes]
    ) -> None:
        self.repo, self.spec, self.task, self.statements = repo, spec, task, statements
        self.paths = head_paths(repo)
        self.root = lean_root(self.paths, task.proof_file or "")
        self.owners = {item.proof_file: item for item in spec.tasks if item.proof_file}
        self.reach = _dependencies(spec, task)
        self.entries: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.problems: list[str] = []
        self.active: list[str] = []

    def refuse(self, text: str) -> None:
        self.problems.append(f"task {self.task.id}: {text}")

    def walk(self, data: bytes, via: str) -> None:
        try:
            wanted = header_imports(data.decode("utf-8"))
        except UnicodeDecodeError:
            self.refuse(f"{via} is not UTF-8 text")
            return
        except HeaderError as error:
            self.refuse(f"{via} {error}")
            return
        for module in wanted:
            self.visit(module, via)

    def visit(self, module: str, via: str) -> None:
        path = f"{self.root}{module_path(module)}"
        library = module.split(".")[0] in LIBRARY_ROOTS
        if path not in self.paths:
            if not library:
                self.refuse(
                    f"{via} imports {module}, which is neither a library of the Lean image nor "
                    f"the file {path} at HEAD"
                )
            return
        if not is_module(module):
            self.refuse(f"{via} imports {module}, a name a project module cannot have")
        elif module in self.active:
            self.refuse(f"{via} imports {module}, which imports it back")
        elif module not in self.files:
            self.add(module, path, via)

    def add(self, module: str, path: str, via: str) -> None:
        owner = self.owners.get(path)
        if owner is not None and owner.id == self.task.id:
            self.refuse(f"{via} imports {module}, which is its own proof file")
            return
        if owner is not None and owner.id not in self.reach:
            self.refuse(
                f"{via} imports {module}, the proof file of task {owner.id}, which task "
                f"{self.task.id} does not depend on"
            )
            return
        writers = [item.id for item in self.spec.tasks if may_write(item.writable, path)]
        if owner is None and writers:
            self.refuse(
                f"{via} imports {module}, a file task {writers[0]} may write that is not a proof "
                "file, so it can be neither pinned nor owned"
            )
            return
        data = self.statements.get(owner.id) if owner is not None else tracked_file(self.repo, path)
        if data is None:
            self.refuse(f"{via} imports {module}, whose file {path} cannot be read at HEAD")
            return
        self.active.append(module)
        self.walk(data, path)
        self.active.pop()
        self.files[module] = data
        entry = {"module": module, "path": path, "sha256": hashlib.sha256(data).hexdigest()}
        self.entries.append(entry | ({"owner": owner.id} if owner is not None else {}))


def case_collisions(modules: list[str]) -> list[tuple[str, str]]:
    """Pairs of modules whose names differ only in case, which a case-folding disk would lay out
    as one file, and each module whose root is a reserved root in other letters."""
    seen: dict[str, str] = {}
    found: list[tuple[str, str]] = []
    reserved = {root.casefold(): root for root in RESERVED_ROOTS}
    for module in modules:
        root = module.split(".")[0]
        if root.casefold() in reserved and root not in RESERVED_ROOTS:
            found.append((reserved[root.casefold()], module))
        other = seen.setdefault(module.casefold(), module)
        if other != module:
            found.append((other, module))
    return found


def upstream_files(
    repo: Path, spec: HandoffSpec, statements: dict[str, bytes]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, bytes], list[str]]:
    """For each proof task, the project files its proof file imports, in the order to compile
    them; the trusted copy of each as a held-out file by bundle path; and what is wrong."""
    entries: dict[str, list[dict[str, Any]]] = {}
    files: dict[str, bytes] = {}
    problems: list[str] = []
    for task in spec.tasks:
        statement = statements.get(task.id)
        if statement is None:
            continue
        walk = _Walk(repo, spec, task, statements)
        walk.walk(statement, task.proof_file or "")
        problems += walk.problems
        sizes = [len(data) for data in walk.files.values()]
        problems += [
            f"task {task.id}: its upstream modules {one} and {two} differ only in case"
            for one, two in case_collisions([item["module"] for item in walk.entries])
        ]
        if len(sizes) > MAX_UPSTREAM_FILES:
            problems.append(
                f"task {task.id}: its proof file has more than {MAX_UPSTREAM_FILES} upstream files"
            )
        elif (
            max(sizes, default=0) > MAX_UPSTREAM_FILE_BYTES or sum(sizes) > MAX_UPSTREAM_TOTAL_BYTES
        ):
            problems.append(f"task {task.id}: its upstream files are too large")
        if walk.entries:
            entries[task.id] = walk.entries
        files |= {
            f"{held_dir(task)}/{held_landing(module)}": data for module, data in walk.files.items()
        }
    return entries, files, problems


def proof_checks(
    task: TaskSpec, statement: bytes, upstream: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The build, statement, axioms and kernel checks of a proof task, in the order tasks list them."""
    base = {"version": 1, "environment": LEAN}
    proof = {"proof_file": task.proof_file}
    ids = {name: f"{task.id}-{name}" for name in PROOF_SUFFIXES}
    return [
        {
            "id": ids["builds"],
            "adapter": CheckAdapter.LEAN_BUILD.value,
            **base,
            "timeout_seconds": task.build_timeout_seconds,
            **proof,
        },
        {
            "id": ids["statement"],
            "adapter": CheckAdapter.LEAN_CHALLENGE.value,
            **base,
            "timeout_seconds": task.check_seconds,
            **proof,
            "target": trusted_target(task),
            "target_sha256": hashlib.sha256(statement).hexdigest(),
            "theorem": theorem_of(task, statement),
            "held_out": held_dir(task),
            **({"upstream": upstream} if upstream else {}),
            **({"source": task.source} if task.source else {}),
            **(
                {"instances": [item.model_dump() for item in task.instances]}
                if task.instances
                else {}
            ),
        },
        {
            "id": ids["axioms"],
            "adapter": CheckAdapter.LEAN_AXIOMS.value,
            **base,
            "timeout_seconds": task.check_seconds,
            **proof,
            "allowed_axioms": list(ALLOWED_AXIOMS),
        },
        {
            "id": ids["kernel"],
            "adapter": CheckAdapter.LEAN_RECHECK.value,
            **base,
            "timeout_seconds": task.check_seconds,
            **proof,
        },
    ]
