"""The machine that holds the repository: a bare remote, the GitHub stand-in, and a publish pass.

`act` runs the same pass `agentctl publish --requested` runs, against the stack's own backend, so
a request made through the dashboard and the real API is published by the real code path. Only the
GitHub edge is a stand-in, and the remote is a bare repository on disk.
"""

import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fake_github import APP_ID, FakeGitHub, private_pem

from relay_domain.control import Wanted, pending
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_publish.publish import branch_name
from relay_publish.requested import publish_requested
from relay_store.backend import Backend

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="controller-1")


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


class Publisher:
    def __init__(self, backend: Backend, checkout: Path, work: Path) -> None:
        self.backend = backend
        self.checkout = checkout
        self.remote = work / "remote.git"
        _git("init", "--quiet", "--bare", str(self.remote))
        _git("-C", str(checkout), "push", "--quiet", str(self.remote), "HEAD:refs/heads/main")
        self.github = FakeGitHub()
        self.github.installed.add("OWNER/REPO")
        self.github.start()
        self.key = Path(tempfile.mkdtemp(prefix="relay-app-key-")) / "app.pem"
        self.key.write_bytes(private_pem(self.github.key))
        self.key.chmod(0o600)
        os.environ["RELAY_GITHUB_APP_ID"] = APP_ID
        os.environ["RELAY_GITHUB_APP_KEY_FILE"] = str(self.key)
        os.environ["RELAY_GITHUB_API"] = self.github.url

    def reset(self) -> None:
        """Forget the pull requests and every branch a run pushed or a test took."""
        self.github.pulls.clear()
        self.github.requests.clear()
        found = _git(
            "-C", str(self.remote), "for-each-ref", "--format=%(refname)", "refs/heads/relay"
        )
        for ref in found.splitlines():
            _git("-C", str(self.remote), "update-ref", "-d", ref)

    def act(self) -> dict[str, Any]:
        """One publishing pass: what the machine holding the repository does when it looks."""
        lines: list[str] = []
        failed = publish_requested(
            self.backend,
            OWNER,
            str(self.remote),
            say=lines.append,
            warn=lambda line: print(line, file=sys.stderr, flush=True),
        )
        return {"lines": lines, "failed": failed}

    def take(self, run_id: str) -> None:
        """Put the run's branch on the remote at another commit, so publishing it will fail."""
        ref = f"HEAD:refs/heads/{branch_name(run_id)}"
        _git("-C", str(self.checkout), "push", "--quiet", str(self.remote), ref)

    def release(self, run_id: str) -> None:
        _git("-C", str(self.remote), "update-ref", "-d", f"refs/heads/{branch_name(run_id)}")

    def reverify(self, run_id: str) -> None:
        """The controller sends the run back to verifying and on to publishing again."""
        records = self.backend.records
        for target in (RunState.VERIFYING, RunState.PUBLISHING):
            records.advance(
                records.run(run_id),
                target,
                actor=CONTROLLER,
                at=datetime.now(UTC),
                rationale=f"the controller moved the run to {target.value}",
            )

    def move(self, run_id: str, state: str) -> None:
        """The controller moves the run to `state`, which must be a move publishing allows."""
        records = self.backend.records
        target = RunState(state)
        records.advance(
            records.run(run_id),
            target,
            actor=CONTROLLER,
            at=datetime.now(UTC),
            rationale=f"the controller moved the run to {target.value}",
        )

    def apply(self, run_id: str) -> str:
        """The controller carries out the run's pending request, as the owner who asked."""
        asked = self.backend.control.control(run_id)
        records = self.backend.records
        assert asked is not None, f"run {run_id} has no request"
        assert pending(asked, records.run(run_id).state), f"run {run_id} has nothing to apply"
        target = {
            Wanted.PAUSED: RunState.PAUSED,
            Wanted.RUNNING: RunState.QUEUED,
            Wanted.CANCELLED: RunState.CANCELLED,
        }[asked.wanted]
        moved = records.advance(
            records.run(run_id),
            target,
            actor=asked.requested_by,
            at=datetime.now(UTC),
            rationale=f"the owner asked for the run to be {asked.wanted.value}",
        )
        return moved.state.value

    def close(self) -> None:
        self.github.stop()
