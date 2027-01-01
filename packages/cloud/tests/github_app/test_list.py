"""The token function's list of repositories: what the owner is asked, and what is written."""

import re
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from browser_stand_in import Browser
from github_helpers import REPOS, Terminal, install_on_open, req, tools_for

from relay_cloud import github_list
from relay_cloud.errors import CloudError
from relay_cloud.github_app import set_up
from relay_cloud.github_host import GitHubHost

PARAMETER = github_list.PARAMETER
ROOT = Path(__file__).resolve().parents[4]


def listed(ssm: Any) -> str:
    return str(ssm.get_parameter(Name=PARAMETER)["Parameter"]["Value"])


def run(
    ssm: Any, github: FakeGitHub, host: GitHubHost, browser: Browser, terminal: Terminal, **kw: Any
) -> Any:
    install_on_open(github, browser, kw.pop("repos", None))
    request = req(choice="new", personal=True, name="relay-test", **kw)
    return set_up(ssm, request, tools_for(host, browser, terminal))


def test_the_owner_chooses_by_name_and_only_those_are_added(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    terminal.answers = ["owner/two"]
    out = run(ssm, github, host, browser, terminal, allow=None)
    assert listed(ssm) == "owner/two"
    assert out.status == "ready"
    assert out.repositories == ("owner/two",)
    assert out.unlisted == ("owner/one",)
    said = capsys.readouterr().out
    assert "relay can open pull requests as" in said
    assert "in: owner/two." in said
    assert "owner/one" in said.split("Installed but not in relay's list")[1]
    assert terminal.asked[-1].startswith("Allow which?")


def test_the_default_is_the_owners_repositories_never_everything(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    out = run(ssm, github, host, browser, terminal, allow=None, wanted=("owner/one",))
    assert listed(ssm) == "owner/one"
    assert out.repositories == ("owner/one",)


def test_with_no_answer_nothing_is_added_and_relay_says_it_cannot_publish(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = run(ssm, github, host, browser, terminal, allow=None)
    assert listed(ssm) == ","
    assert out.status == "not_listed"
    assert out.repositories == ()
    assert "can't open pull requests anywhere yet" in capsys.readouterr().out


def test_an_app_on_every_repository_gets_a_warning_and_no_default(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def everywhere() -> None:
        github.install(list(github.apps.values())[-1], "owner", REPOS, selection="all")

    browser.installs = everywhere
    out = set_up(
        ssm, req(choice="new", personal=True, allow=None), tools_for(host, browser, terminal)
    )
    assert "every repository you own" in capsys.readouterr().out
    assert terminal.asked[-1].endswith("[none]: ")
    assert out.status == "not_listed"
    assert listed(ssm) == ","


def test_entries_the_owner_has_are_kept_and_none_is_removed(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    ssm.put_parameter(
        Name=PARAMETER, Value="mine/keep, not a repo ,other/gone", Type="String", Overwrite=True
    )
    run(ssm, github, host, browser, terminal, allow="owner/one")
    assert listed(ssm) == "mine/keep,not a repo,other/gone,owner/one"


def test_a_repository_in_both_is_the_only_one_relay_may_use(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssm.put_parameter(Name=PARAMETER, Value="owner/one,elsewhere/x", Type="String", Overwrite=True)
    out = run(ssm, github, host, browser, terminal, allow="none", wanted=("owner/one", "owner/two"))
    assert out.repositories == ("owner/one",)
    assert out.unlisted == ("owner/two",)
    assert out.missing == ("owner/two",)
    assert listed(ssm) == "owner/one,elsewhere/x"
    assert "in: owner/one." in capsys.readouterr().out


def test_no_list_means_the_worker_is_off_and_nothing_is_claimed(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssm.delete_parameter(Name=PARAMETER)
    out = run(ssm, github, host, browser, terminal)
    assert out.status == "not_listed"
    assert out.repositories == ()
    said = capsys.readouterr().out
    assert "does not exist yet" in said
    assert "relay can open pull requests" not in said


def test_a_list_that_would_pass_the_size_limit_is_not_written(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    held = ",".join(f"mine/{'x' * 80}{n}" for n in range(46))
    ssm.put_parameter(Name=PARAMETER, Value=held, Type="String", Overwrite=True)
    with pytest.raises(CloudError, match="4096"):
        run(ssm, github, host, browser, terminal, repos=[f"owner/{'y' * 90}{n}" for n in range(5)])
    assert listed(ssm) == held


def test_a_list_changed_while_the_owner_chose_is_not_overwritten(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    def answer(label: str) -> str:
        terminal.asked.append(label)
        ssm.put_parameter(Name=PARAMETER, Value="someone/else", Type="String", Overwrite=True)
        return "all"

    install_on_open(github, browser)
    tools = tools_for(host, browser, terminal, read=answer)
    with pytest.raises(CloudError, match="changed while you were choosing"):
        set_up(ssm, req(choice="new", personal=True, allow=None, name="relay-test"), tools)
    assert listed(ssm) == "someone/else"


def test_a_name_that_is_not_installed_is_refused_before_any_write(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    with pytest.raises(CloudError, match="not installed"):
        run(ssm, github, host, browser, terminal, allow="owner/nope")
    assert listed(ssm) == ","


def test_a_repository_name_that_is_not_owner_slash_name_is_refused() -> None:
    assert not github_list.valid("no-slash")
    assert not github_list.valid("a/b/c")
    assert github_list.valid("owner/repo.name-1")


def test_the_platform_ignores_the_value_so_a_write_plans_no_change() -> None:
    text = (ROOT / "infra/relay/worker.tf").read_text()
    block = re.search(r'resource "aws_ssm_parameter" "worker_hand_edited" \{.*?\n\}\n', text, re.S)
    assert block is not None
    assert "ignore_changes = [value]" in block.group(0)
    assert f'"{PARAMETER}"' in text


def test_a_second_run_does_not_ask_again_about_repositories_it_was_told_to_leave(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run(ssm, github, host, browser, terminal, allow="owner/one")
    capsys.readouterr()
    terminal.asked.clear()
    again = set_up(
        ssm,
        req(choice="new", personal=True, allow=None),
        tools_for(host, browser, terminal),
    )
    assert terminal.asked == []
    assert again.repositories == ("owner/one",)
    said = capsys.readouterr().out
    assert "Installed but not in relay's list, so not used: owner/two. To allow one, run" in said
    assert listed(ssm) == "owner/one"
    added = set_up(
        ssm,
        req(choice="new", personal=True, allow="owner/two"),
        tools_for(host, browser, terminal),
    )
    assert added.repositories == ("owner/one", "owner/two")
    assert listed(ssm) == "owner/one,owner/two"


def test_a_plain_rerun_asks_while_relay_can_use_no_repository_and_then_stays_quiet(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    request = req(choice="new", personal=True, allow=None, name="relay-test")
    first = set_up(ssm, request, tools_for(host, browser, terminal, install_seconds=0.3))
    assert first.status == "not_installed"
    github.install(next(iter(github.apps.values())), "owner", REPOS)
    capsys.readouterr()
    terminal.answers = ["owner/one"]

    second = set_up(ssm, request, tools_for(host, browser, terminal))
    assert terminal.asked[-1].startswith("Allow which?")
    assert second.status == "ready"
    assert second.repositories == ("owner/one",)
    assert listed(ssm) == "owner/one"

    terminal.asked.clear()
    third = set_up(ssm, request, tools_for(host, browser, terminal))
    assert terminal.asked == []
    assert third.repositories == ("owner/one",)
    assert listed(ssm) == "owner/one"


def test_the_refusal_names_the_repository_without_the_app_and_adds_none(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    with pytest.raises(CloudError) as refused:
        run(ssm, github, host, browser, terminal, allow="owner/one,owner/nope")
    said = str(refused.value)
    assert "The App can't use owner/nope, so I added nothing" in said
    assert "owner/one" not in said
    assert "/installations/new" in said
    assert listed(ssm) == ","


@pytest.mark.parametrize("allow", ["owner/one", "owner/one,owner/two"])
def test_a_repository_already_in_the_list_is_said_to_be_there(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
    allow: str,
) -> None:
    ssm.put_parameter(Name=PARAMETER, Value=allow, Type="String", Overwrite=True)
    out = run(ssm, github, host, browser, terminal, allow="owner/one")
    assert out.status == "ready"
    said = capsys.readouterr().out
    assert "owner/one is already in relay's list." in said
    assert "not installed" not in said
    assert listed(ssm) == allow


def test_a_name_typed_in_another_case_is_added_as_github_spells_it(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    out = run(ssm, github, host, browser, terminal, allow="Owner/One")
    assert listed(ssm) == "owner/one"
    assert out.repositories == ("owner/one",)


def test_a_suspended_installation_is_not_called_not_installed(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run(ssm, github, host, browser, terminal, allow="none")
    app = list(github.apps.values())[-1]
    github.install(app, "org", ["org/held"], suspended=True, kind="Organization")
    capsys.readouterr()
    with pytest.raises(CloudError) as refused:
        set_up(ssm, req(personal=True, allow="org/held"), tools_for(host, browser, terminal))
    said = str(refused.value)
    assert "installation on org is suspended" in capsys.readouterr().out
    assert "The App can't use org/held" in said
    assert "suspended or lacks a permission" in said
    assert listed(ssm) == ","
