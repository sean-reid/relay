"""The GitHub App step on an install that is already there, against the AWS stand-in and a fake
GitHub on loopback."""

import stat
from pathlib import Path

import pytest
from app_github import FakeGitHub
from app_step import ARGS, ID, KEY, LIST, owner_box, parameter
from stand_in_state import Standard

from stand_in_world import Terminal, run_without_terminal

pytestmark = pytest.mark.tofu


def test_skipping_the_app_does_not_fail_up_and_an_existing_app_can_be_added_later(
    restored: Standard, github: FakeGitHub, tmp_path: Path
) -> None:
    moto, box = restored.moto, restored.sandbox
    first = restored.first
    assert "Skipped the GitHub App." in first.output
    assert (
        "GitHub App: not set up, so relay can't open pull requests by itself. "
        "Run `uv run relay-cloud up` again to set it up."
    ) in first.output
    assert parameter(moto, ID) is None
    quiet = run_without_terminal(owner_box(box, github, None), ARGS)
    assert quiet.code == 0, quiet.output[-2000:]
    assert "There is no terminal to ask in, so I am skipping the GitHub App." in quiet.output
    assert "GitHub App: not set up, so relay can't open pull requests by itself." in quiet.output
    app = github.make_app("mine")
    github.install(app, "owner", ["owner/one", "owner/two"])
    pem = tmp_path / "app.pem"
    pem.write_text(app.pem)
    pem.chmod(stat.S_IRUSR | stat.S_IWUSR)
    later = Terminal(
        owner_box(box, github, None),
        [
            *ARGS,
            "--github-app",
            "existing",
            "--github-app-id",
            str(app.app_id),
            "--github-app-key-file",
            str(pem),
            "--github-allow",
            "owner/two",
        ],
    )
    second = later.finish()
    assert second.code == 0, second.output[-3000:]
    assert "Nothing to change" in second.output
    assert (
        "GitHub App: 'mine' is set up. relay can open pull requests in owner/two." in second.output
    )
    assert parameter(moto, ID) == str(app.app_id)
    assert parameter(moto, KEY) == app.pem
    assert parameter(moto, LIST) == "owner/two"
