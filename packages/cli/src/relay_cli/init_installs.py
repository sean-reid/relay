"""What `agentctl init` says before submit about the dependencies a run installs: what the install
refuses, what a committed copy overrides, and what a task that changes the lock means."""

from pathlib import Path

from relay_cli.init_files import tracked_file
from relay_cli.init_spec import HandoffSpec, TaskSpec
from relay_domain import dependency_files as files
from relay_domain.manifest import TaskKind
from relay_store.gitio import git

COMMITTED = {"typescript": ".npm-cache", "go": "vendor", "rust": "vendor"}
NAMES_SHOWN = 6


def _names(names: list[str]) -> str:
    return ", ".join(names[:NAMES_SHOWN]) + (" and more" if len(names) > NAMES_SHOWN else "")


def _problems(lock: str, found: files.Unusable) -> list[str]:
    """One sentence for each way the packages of `lock` cannot be installed."""
    said = []
    if found.git:
        said.append(f"{lock} lists {_names(found.git)} from git, which relay does not install")
    if found.sdist:
        said.append(
            f"{lock} lists {_names(found.sdist)} with no wheel, and relay installs wheels only"
        )
    if found.other:
        said.append(f"{lock} lists {_names(found.other)} from outside the public registry")
    return said


def _python(repo: Path) -> list[str]:
    lock = tracked_file(repo, "uv.lock")
    if lock is not None:
        return _problems("uv.lock", files.uv_lock(lock, tracked_file(repo, "pyproject.toml")))
    raw = tracked_file(repo, "requirements.txt")
    return _problems("requirements.txt", files.requirements(raw)) if raw is not None else []


def _node(repo: Path) -> list[str]:
    for name in files.NODE_LOCKS:
        if (raw := tracked_file(repo, name)) is not None:
            return _problems(name, files.npm_lock(raw))
    return []


def _go(repo: Path) -> list[str]:
    raw = tracked_file(repo, "go.mod")
    unfetchable = files.go_module_file(raw) if raw is not None else []
    if not unfetchable:
        return []
    return [
        f"go.mod names {_names(unfetchable)}, which the public module proxy does not serve "
        "or which sits outside the repository"
    ]


def _not_code(task: TaskSpec) -> bool:
    return task.document is not None or task.kind is not TaskKind.CODE


def _size(repo: Path, directory: str) -> int | None:
    """The bytes the commit holds under `directory`, or None when it holds nothing there."""
    listed = git(
        repo, "ls-tree", "-r", "-l", "-z", "--full-tree", "HEAD", "--", f"{directory}/", check=False
    )
    sizes = [
        int(entry.split(b"\t")[0].split()[-1])
        for entry in listed.stdout.split(b"\0")
        if entry and entry.split(b"\t")[0].split()[-1].isdigit()
    ]
    return sum(sizes) if sizes else None


def _shown(size: int) -> str:
    return f"{size / (1 << 20):.1f} MiB" if size >= 1 << 20 else f"{max(size >> 10, 1)} KiB"


def install_warnings(spec: HandoffSpec, repo: Path) -> list[str]:
    """Warnings for each task whose lock prove would refuse, and for a committed vendor/ or
    .npm-cache that wins over the lock, once each."""
    detectors = {None: _python, "typescript": _node, "go": _go}
    found: list[str] = []
    cached: dict[str, list[str]] = {}
    for task in spec.tasks:
        if _not_code(task):
            continue
        if task.language in detectors:
            found += [f"task {task.id}: {said}" for said in detectors[task.language](repo)]
        if task.language in COMMITTED:
            cached.setdefault(COMMITTED[task.language], []).append(task.id)
    for directory, tasks in cached.items():
        size = _size(repo, directory)
        if size is not None:
            found.append(
                f"the commit holds {directory}/ ({_shown(size)}), which task "
                f"{', '.join(tasks)} installs from as it is instead of the lock; it adds that "
                "much to the repository"
            )
    return found


def change_notes(spec: HandoffSpec) -> list[str]:
    """What a `dependencies: change` task means for the run that carries it."""
    return [
        f"task {task.id} changes dependencies: it may write the lock files and the manifests, "
        "but the checks in this run install the lock the commit already has, so re-submit "
        "from the new commit once it lands"
        for task in spec.tasks
        if task.dependencies == "change"
    ]
