import subprocess
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fake_github import APP_ID, TOKEN, FakeGitHub, ManualClock, private_pem

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.stacking import MilestoneRecord, MilestoneState, StackRecord
from relay_domain.tasks import CheckRecord
from relay_publish.appconfig import AppConfig
from relay_publish.github_app import GitHubApp
from relay_publish.landing import LandingRun, land_step
from relay_publish.landing_result import (
    Step,
    Stepped,
    stack_after,
)
from relay_publish.stacktext import LandingText, MilestoneText
from relay_store.stack import move_milestone, next_version
from repo_fixture import isolated_git

REPOSITORY = "sean-reid/relay"
RUN_ID = "abcd1234-0001"
AT = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
INTEGRATION = f"relay/run-{RUN_ID[:8]}/integration"


def _git(directory: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class MemoryStack:
    """Milestone records saved the way the real stores save them: compare, then bump."""

    def __init__(self) -> None:
        self.records: dict[str, MilestoneRecord] = {}

    def save_milestone(
        self, record: MilestoneRecord, expected_version: int | None
    ) -> MilestoneRecord:
        held = self.records[record.milestone_id]
        assert held.version == expected_version
        saved = record.model_copy(update={"version": next_version(expected_version)})
        self.records[record.milestone_id] = saved
        return saved


class LandingWorld:
    """A bare repository behind the fake GitHub, a clone that builds commits, and the records."""

    def __init__(self, root: Path, github: FakeGitHub) -> None:
        self.github = github
        self.bare = root / "remote.git"
        self.work = root / "work"
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.bare)], check=True)
        subprocess.run(["git", "init", "--quiet", str(self.work)], check=True)
        self.git("remote", "add", "origin", str(self.bare))
        self.source = self.commit("base")
        self.push(self.source, "main")
        github.attach(REPOSITORY, self.bare)
        self.pulls = GitHubApp(TOKEN, github.url, github.clock.sleep)
        self.run = LandingRun(RUN_ID, REPOSITORY, "main", self.source)
        self.stack = StackRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            version=0,
            updated_at=AT,
            integration_branch=INTEGRATION,
        )
        self.store = MemoryStack()
        self.text = LandingText("add the parser and the printer", ())
        self.tip = self.source

    def git(self, *args: str) -> str:
        return _git(self.work, *args)

    def commit(self, name: str, parent: str | None = None) -> str:
        if parent:
            self.git("checkout", "--quiet", "--detach", parent)
        (self.work / name).write_text(name)
        self.git("add", name)
        self.git("commit", "--quiet", "--message", name)
        return self.git("rev-parse", "HEAD")

    def name(self, milestone_id: str) -> None:
        text = MilestoneText(milestone_id, f"Add {milestone_id}")
        self.text = replace(self.text, milestones=(*self.text.milestones, text))

    def milestone(self, name: str, head: str | None = None) -> MilestoneRecord:
        """A checked milestone built on the integration tip so far, with its merged commit."""
        head = head or self.commit(f"{name}.txt", self.source)
        merged = head
        if self.tip != self.source:
            self.git("checkout", "--quiet", "--detach", self.tip)
            self.git("merge", "--quiet", "--no-ff", "--message", f"merge {name}", head)
            merged = self.git("rev-parse", "HEAD")
        base, self.tip = self.tip, merged
        self.name(name)
        passed = CheckRecord(
            check_id="tests",
            version=1,
            adapter=CheckAdapter.COMMAND,
            outcome=CheckOutcome.PASSED,
            commit=merged,
        )
        return MilestoneRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            milestone_id=name,
            state=MilestoneState.CHECKED,
            version=0,
            updated_at=AT,
            head=head,
            base=base,
            merged_head=merged,
            checks=(passed,),
        )

    def failed(self, name: str) -> MilestoneRecord:
        self.name(name)
        return MilestoneRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            milestone_id=name,
            state=MilestoneState.FAILED,
            version=0,
            updated_at=AT,
            problem="the build broke on a secret detail",
        )

    def records(self, *milestones: MilestoneRecord) -> None:
        self.store.records = {record.milestone_id: record for record in milestones}

    def step(self) -> Step:
        return land_step(
            repo=self.work,
            remote=str(self.bare),
            run=self.run,
            stack=self.stack,
            milestones=tuple(self.store.records.values()),
            text=self.text,
            pulls=self.pulls,
            env=None,
            now=lambda: AT,
        )

    def apply(self, step: Stepped) -> None:
        if step.stack_changes:
            saved = stack_after(self.stack, step, AT)
            self.stack = saved.model_copy(update={"version": self.stack.version + 1})
        if step.target_state is not None:
            assert step.milestone_id is not None
            move_milestone(
                self.store,  # type: ignore[arg-type]
                self.store.records[step.milestone_id],
                step.target_state,
                AT,
                **step.milestone_changes,
            )

    def drive(self, limit: int = 60) -> list[Step]:
        """Step and store until a result that is not `Stepped`; every step, the last included."""
        seen: list[Step] = []
        for _ in range(limit):
            step = self.step()
            seen.append(step)
            if not isinstance(step, Stepped):
                return seen
            self.apply(step)
        raise AssertionError("landing did not settle")

    def state(self, name: str) -> MilestoneState:
        return self.store.records[name].state

    def branches(self) -> dict[str, str]:
        listing = _git(self.bare, "for-each-ref", "--format=%(refname:short) %(objectname)")
        return {line.split()[0]: line.split()[1] for line in listing.splitlines()}

    def pull_list(self) -> list[tuple[int, str, str, str]]:
        return [
            (p["number"], p["branch"], p["base"], "merged" if p["merged_at"] else p["state"])
            for p in self.github.pulls
        ]

    def snapshot(self) -> tuple[Any, ...]:
        for pull in self.github.pulls:
            self.github._item(pull)
        bodies = [(p["number"], p["body"], p["title"]) for p in self.github.pulls]
        return (self.branches(), self.pull_list(), bodies, dict(self.github.comments))

    def sync(self) -> None:
        self.pulls.find(REPOSITORY, INTEGRATION, "main")

    def push(self, commit: str, branch: str) -> None:
        self.git("push", "--quiet", "origin", f"{commit}:refs/heads/{branch}")

    def patches(self) -> int:
        return len([seen for seen in self.github.requests if seen.method == "PATCH"])


@pytest.fixture
def world(tmp_path: Path, github: FakeGitHub) -> Iterator[LandingWorld]:
    made = LandingWorld(tmp_path, github)
    yield made
    made.pulls.close()


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture(scope="session")
def app_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def github(app_key: rsa.RSAPrivateKey) -> Iterator[FakeGitHub]:
    fake = FakeGitHub(app_key, ManualClock())
    fake.installed.add("sean-reid/relay")
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def config(github: FakeGitHub, tmp_path: Path) -> AppConfig:
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(github.key))
    key.chmod(0o600)
    return AppConfig(APP_ID, key, github.url)
