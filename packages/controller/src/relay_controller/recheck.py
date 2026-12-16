"""Run one check of an attempt again on this machine, in the sandbox the worker ran it in."""

import shlex
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.container import HOME, PATH, available
from relay_controller.container_checks import ENVIRONMENT, ContainerRunner
from relay_controller.deps_source import CommitSource
from relay_controller.dockerio import image_tag
from relay_controller.environments import container_sandboxes, environment
from relay_controller.prove_runner import DockerUnavailableError, cache_root
from relay_controller.sandbox_labels import sandbox_labels
from relay_controller.verify import candidate_programs, candidate_setups, checked, touched_by
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.opening import OpenedAttempt
from relay_domain.tasks import CheckRecord

LOG_BYTES = 16 << 20


class RecheckError(Exception):
    """The check cannot be run here, and why."""


@dataclass(frozen=True)
class Rechecked:
    record: CheckRecord
    log: bytes


def definition_of(opened: OpenedAttempt, check_id: str) -> CheckDefinition:
    """The command check `check_id` of the attempt's task, which runs here as it ran there."""
    for found in opened.checks:
        if found.id != check_id:
            continue
        if found.held_out is not None:
            raise RecheckError(f"check {check_id} holds out files, so it cannot be run here")
        if found.adapter is not CheckAdapter.COMMAND:
            raise RecheckError(
                f"check {check_id} is a {found.adapter.value} check; only command checks run here"
            )
        return found
    raise RecheckError(f"task {opened.task.id} has no check {check_id}")


def commit_of(opened: OpenedAttempt) -> str:
    found = opened.attempt.result.candidate_commit if opened.attempt.result else None
    if found is None:
        raise RecheckError(f"attempt {opened.attempt.attempt_id} gave no commit")
    return found


def image_reference(name: str) -> str | None:
    """The tag of the image environment `name` runs in, which `recheck` builds when it is absent;
    None when the environment or its build files are not on this machine."""
    try:
        spec = environment(name)
        return image_tag(spec.image_dir / "Dockerfile", spec.image_name)
    except (ValueError, OSError):
        return None


def docker_command(definition: CheckDefinition) -> str | None:
    """A shell command, run in a checkout, that copies its tracked files, with no .git, and runs
    the check on the copy in its environment's image with the options and variables the worker's
    sandbox gives it. None when there is no image."""
    image = image_reference(definition.environment)
    if image is None:
        return None
    spec = environment(definition.environment)
    variables = {"HOME": HOME, "PATH": PATH, **spec.env, **ENVIRONMENT}
    words = [
        "docker run --rm --network none --init --read-only --cap-drop ALL",
        "--security-opt no-new-privileges",
        '--user "$(id -u):$(id -g)" --workdir /work',
        f"--memory {spec.memory} --memory-swap {spec.memory}",
        f"--tmpfs /tmp:rw,nosuid,nodev,exec,mode=1777,size={spec.tmp_size}",
        f"--tmpfs {HOME}:rw,nosuid,nodev,exec,mode=1777,size={spec.home_size}",
        '--mount type=bind,source="$copy",target=/work',
        f"--entrypoint env {shlex.quote(image)}",
        *(shlex.quote(f"{name}={value}") for name, value in variables.items()),
        "--",
        shlex.join(definition.argv),
    ]
    copy = 'copy="$(mktemp -d)" && git ls-files -z | tar --null -T - -cf - | tar -xf - -C "$copy"'
    return f'{copy} && {" ".join(words)}; rm -rf "$copy"'


def recheck(
    opened: OpenedAttempt,
    check_id: str,
    checkout: Path,
    say: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
) -> Rechecked:
    """Run the check on the attempt's commit, read from `checkout`, as the controller ran it.

    The commit is exported without a repository, the environment's image is built if it is not
    here, the dependencies of the lock at the run's source commit are mounted, and the check
    runs in the image with no network. Raises RecheckError for a check that cannot run here and
    DockerUnavailableError when no Docker daemon answers.
    """
    definition = definition_of(opened, check_id)
    commit = commit_of(opened)
    if not available():
        raise DockerUnavailableError(
            "Docker is not answering, so the check cannot run in the worker's image"
        )
    names = [definition.environment]
    with tempfile.TemporaryDirectory(prefix="relay-recheck-") as scratch_name:
        scratch = Path(scratch_name)
        workspace = Workspace(scratch / "work", datetime.now(UTC))
        workspace.import_bundle(checkout, commit)
        sandboxes = container_sandboxes(sandbox_labels(scratch))
        for name in names:
            say(f"relay: preparing the {name} image")
            sandboxes.get(name)
        runner = ContainerRunner(sandboxes)
        prepare = runner.prepare(cache_root(), say)
        with prepare(CommitSource(workspace, opened.source_commit), names) as installed:
            changed = [
                change.path for change in workspace.changes(opened.attempt.base_commit, commit)
            ]
            (record,) = checked(
                workspace,
                [definition],
                commit,
                "recheck",
                scratch / "run",
                "checks",
                runner.bound(installed) if installed else runner,
                None,
                candidate_programs(opened.task, [definition], _protecting(opened), {}),
                candidate_setups=candidate_setups([definition], changed),
                touched=touched_by(opened.task, changed),
            )
        log = scratch / "run" / record.output if record.output else None
        return Rechecked(record, _read(log))


def _protecting(opened: OpenedAttempt) -> list[CheckDefinition]:
    """The checks that protect paths, as the verifier had them: the task's, and one that stands
    for every glob the run's other checks protect."""
    others = CheckDefinition(
        id="protected",
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment=opened.task.environment,
        argv=("true",),
        timeout_seconds=1,
        protected_paths=opened.protected_paths,
    )
    return [*opened.checks, others]


def _read(log: Path | None) -> bytes:
    if log is None or not log.is_file() or log.is_symlink():
        return b""
    with log.open("rb") as handle:
        return handle.read(LOG_BYTES)
