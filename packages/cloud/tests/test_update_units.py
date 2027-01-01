"""What `update` decides and says, apart from the stand-in: that it covers every function relay
ships, how a commit compares to the install's, and its screens word for word."""

import base64
import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber
from help_plain import help_of

from relay_cloud import ancestry, build, commits, forward, lambdas, update
from relay_cloud.checkout import Checkout
from relay_cloud.errors import CloudError
from relay_cloud.parts import FUNCTIONS, SCRIPTS
from relay_cloud.plans import Plan
from relay_cloud.survey import Function, Machine, Site, Survey
from relay_cloud.update_screen import Facts, behind, changes, readback, render
from repo_fixture import Repo, isolated_git

ROOT = Path(__file__).resolve().parents[3]
SHA = base64.b64encode(bytes(range(32))).decode()
OTHER = base64.b64encode(bytes(range(1, 33))).decode()
HEAD = "1a225f9564f5" + "0" * 28
BASE = "f8c20006a64a" + "0" * 28


def test_every_function_relay_ships_is_covered_by_update() -> None:
    """A function added to infra with no entry in the parts table would be left on its old code
    by every update, which is how a function ends up three days behind the rest."""
    declared = {}
    for path in sorted((ROOT / "infra").rglob("*.tf")):
        text = path.read_text()
        for found in re.finditer(r'resource "aws_lambda_function" "(\w+)" \{', text):
            body = text[found.end() : text.index("\n}\n", found.end())]
            matched = re.search(r"^\s*handler\s*=\s*(.+)$", body, re.MULTILINE)
            assert matched, f"{found.group(1)} in {path.name} has no handler"
            declared[found.group(1)] = (path, matched.group(1).strip())
    assert declared, "no Lambda function found under infra"
    assert set(declared) == {part.resource for part in FUNCTIONS}
    for part in FUNCTIONS:
        path, handler = declared[part.resource]
        if handler.startswith("var."):
            handler = default_of(path.parent / "variables.tf", handler[4:])
        module = handler.strip('"').split(".")[0]
        owners = [p.parent.parent.name for p in (ROOT / "packages").glob(f"*/src/{module}")]
        assert len(owners) == 1, f"{part.resource} runs {handler}, which no package holds"
        script = (ROOT / "scripts" / SCRIPTS[part.package]).read_text()
        built = re.search(r"for package in ([a-z ]+); do", script)
        assert built is not None, SCRIPTS[part.package]
        assert owners[0] in built.group(1).split(), (
            f"{part.resource} runs {handler}, and {SCRIPTS[part.package]} does not build "
            f"packages/{owners[0]}"
        )


def default_of(variables: Path, name: str) -> str:
    text = variables.read_text()
    block = text[text.index(f'variable "{name}"') :]
    found = re.search(r'default\s*=\s*"([^"]+)"', block)
    assert found is not None, name
    return found.group(1)


def test_every_package_relay_builds_for_a_function_is_built_by_update() -> None:
    scripts = {path.name for path in (ROOT / "scripts").glob("package-*.sh")}
    assert scripts == set(SCRIPTS.values())
    assert set(update.PACKAGERS) == set(SCRIPTS)
    for key, script in SCRIPTS.items():
        stem = script.removeprefix("package-").removesuffix(".sh")
        assert update.PACKAGERS[key] is getattr(build, f"package_{stem}")
    assert {part.package for part in FUNCTIONS} == set(SCRIPTS)


def test_the_readers_of_a_manifest_come_before_the_api() -> None:
    names = [part.resource for part in FUNCTIONS]
    assert names == ["broker", "lifecycle", "notify", "api"]


def test_a_code_hash_is_the_base64_of_the_zips_sha256(tmp_path: Path) -> None:
    package = tmp_path / "p.zip"
    package.write_bytes(b"not really a zip" * 200_000)
    expected = base64.b64encode(hashlib.sha256(package.read_bytes()).digest()).decode()
    assert lambdas.package_sha(package) == expected


@pytest.fixture
def history(tmp_path: Path) -> dict[str, str]:
    """a, then b and c on top of it, and d beside them."""
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "repo")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        repo.write("f", "a")
        found = {"root": str(repo.root), "a": repo.commit("a")}
        repo.write("f", "b")
        found["b"] = repo.commit("b")
        repo.write("f", "c")
        found["c"] = repo.commit("c")
        repo.git("checkout", "--quiet", "-b", "side", found["a"])
        repo.write("g", "d")
        found["d"] = repo.commit("d")
        repo.git("tag", "release-1", found["b"])
        return found


@pytest.mark.parametrize(
    ("installed", "head", "expected"),
    [
        ("b", "b", ancestry.SAME),
        ("b", "c", ancestry.NEWER),
        ("c", "b", ancestry.OLDER),
        ("c", "d", ancestry.DIVERGED),
        ("d", "c", ancestry.DIVERGED),
    ],
)
def test_a_commit_is_the_same_newer_older_or_on_another_line(
    history: dict[str, str], installed: str, head: str, expected: str
) -> None:
    root = Path(history["root"])
    assert ancestry.relation(root, {}, history[installed], history[head]) == expected


def test_a_tag_is_read_and_a_commit_the_checkout_lacks_is_unknown(history: dict[str, str]) -> None:
    root = Path(history["root"])
    assert ancestry.relation(root, {}, "release-1", history["c"]) == ancestry.NEWER
    assert ancestry.relation(root, {}, "0" * 40, history["c"]) == ancestry.UNKNOWN
    assert ancestry.relation(root, {}, "--upload-pack=x", history["c"]) == ancestry.UNKNOWN
    assert ancestry.relation(root, {}, "", history["c"]) == ancestry.UNKNOWN


def test_an_older_commit_is_refused_without_the_flag_and_goes_with_it(
    history: dict[str, str],
) -> None:
    root = Path(history["root"])
    known = {history["c"]: ["API", "worker release"]}
    with pytest.raises(CloudError) as older:
        forward.require_forward(Checkout(root), {}, known, history["b"], False, {})
    text = str(older.value)
    assert f"which is older than {history['c'][:12]}, which the API and worker release runs" in text
    assert "I changed nothing." in text
    assert "`uv run relay cloud update --allow-older`" in text
    assert forward.require_forward(Checkout(root), {}, known, history["b"], True, {}) == (
        (("API", history["c"]), ("worker release", history["c"])),
        (),
    )
    assert forward.require_forward(
        Checkout(root), {}, {history["b"]: ["API"]}, history["c"], False, {}
    ) == (
        (),
        (),
    )
    assert forward.require_forward(
        Checkout(root), {}, {history["b"]: ["API"]}, history["b"], False, {}
    ) == (
        (),
        (),
    )


def test_a_commit_this_checkout_lacks_is_not_called_going_back(history: dict[str, str]) -> None:
    root = Path(history["root"])
    back, unsure = forward.require_forward(
        Checkout(root), {}, {"0" * 40: ["API"]}, history["b"], True, {}
    )
    assert back == ()
    assert unsure == (("API", "0" * 40),)


def test_every_commit_the_install_holds_is_compared_and_the_part_is_named(
    history: dict[str, str],
) -> None:
    root = Path(history["root"])
    known = {history["b"]: ["worker release"], history["c"]: ["token function"]}
    with pytest.raises(CloudError, match="which the token function runs"):
        forward.require_forward(Checkout(root), {}, known, history["b"], False, {})


def test_a_commit_on_another_line_and_an_unknown_one_are_refused_in_their_own_words(
    history: dict[str, str],
) -> None:
    root = Path(history["root"])
    with pytest.raises(CloudError, match="on another line from"):
        forward.require_forward(
            Checkout(root), {}, {history["c"]: ["API"]}, history["d"], False, {}
        )
    with pytest.raises(CloudError, match="which this checkout does not hold"):
        forward.require_forward(Checkout(root), {}, {"0" * 40: ["API"]}, history["d"], False, {})


def function(resource: str, version: str, *, current: bool, **more: object) -> Function:
    part = next(p for p in FUNCTIONS if p.resource == resource)
    names = {
        "broker": "relay-github-token",
        "lifecycle": "relay-lifecycle",
        "notify": "relay-notify",
        "api": "relay-api",
    }
    served = lambdas.Served(version, SHA if current else OTHER)
    return Function(
        part,
        names[resource],
        served,
        current,
        bool(more.get("pending")),
        None,
        HEAD if current else None,
        HEAD,
    )


def survey(*, behind: bool, ran: str | None = BASE) -> Survey:
    items = tuple(
        function(p.resource, "2" if not behind else "1", current=not behind) for p in FUNCTIONS
    )
    site = Site(3 if behind else 0, 1 if behind else 0, False)
    machine = Machine(BASE if behind else HEAD, ran, BASE if behind else HEAD)
    return Survey(items, site, machine)


def plan_with_one_update() -> Plan:
    return Plan(
        {"aws_lambda_function.lifecycle[0]": ("update",)},
        {"aws_lambda_function.lifecycle[0]": "aws_lambda_function"},
        {},
        {"aws_lambda_function.lifecycle[0]": ["environment"]},
    )


def unknown_survey() -> Survey:
    """Every function runs code the commit file does not know, and the worker is ahead."""
    items = tuple(
        Function(p, n, lambdas.Served("1", OTHER), False, False, None, None, HEAD)
        for p, n in zip(
            FUNCTIONS,
            ("relay-github-token", "relay-lifecycle", "relay-notify", "relay-api"),
            strict=True,
        )
    )
    return Survey(items, Site(1, 0, False), Machine(BASE, None, HEAD))


def facts_for(**more: object) -> Facts:
    plan = more.pop("plan", plan_with_one_update())
    survey_ = more.pop("survey", unknown_survey())
    return Facts(
        "123456789012",
        "us-west-2",
        "work",
        "arn:aws:iam::123456789012:user/owner",
        HEAD,
        plan,  # type: ignore[arg-type]
        survey_,  # type: ignore[arg-type]
        **more,  # type: ignore[arg-type]
    )


UNKNOWN_SCREEN = f"""
Account 123456789012, region us-west-2, using work (arn:aws:iam::123456789012:user/owner).

I will bring this install to commit {HEAD[:12]} of main.

  Packages            uploaded to the state bucket first
  Infrastructure      1 to update, 0 to create, 0 to delete
                      aws_lambda_function.lifecycle[0] (environment)
  Token function      commit unknown -> {HEAD[:12]}
  Lifecycle function  commit unknown -> {HEAD[:12]}
  Notify function     commit unknown -> {HEAD[:12]}
  Worker release      {BASE[:12]} -> {HEAD[:12]}, from its next start
  API                 commit unknown -> {HEAD[:12]}
  Dashboard           1 file

A part with an unknown commit could be running newer code than this.
Each function is checked after it moves and put back if the check fails.
The worker isn't started, and your keys, GitHub App and answers stay as they are.
This adds no monthly cost.

Nothing has been changed in AWS so far."""


def test_the_screen_for_unknown_functions_and_a_newer_worker_release_word_for_word() -> None:
    assert render(facts_for(unknown=("token function",))) == UNKNOWN_SCREEN


def test_the_screen_says_when_it_goes_back_and_when_it_cannot_tell() -> None:
    shown = render(
        facts_for(
            backwards=(("worker release", BASE),),
            unsure=(("API", "0" * 40),),
        )
    )
    assert (
        f"Going back, because you passed --allow-older: the worker release from {BASE[:12]}. "
        "Older code may not read what newer code wrote."
    ) in shown
    assert (
        "This checkout does not hold 000000000000, which the API runs, so I can't tell whether "
        "this goes back. --allow-older moves it anyway."
    ) in shown
    assert "could be running newer code" not in shown


def test_a_cost_that_really_changes_is_said_and_a_missing_worker_is_too() -> None:
    created = Plan(
        {"aws_cloudwatch_metric_alarm.x": ("create",)},
        {"aws_cloudwatch_metric_alarm.x": "aws_cloudwatch_metric_alarm"},
        {},
        {},
    )
    shown = render(facts_for(plan=created))
    assert "This adds no monthly cost." not in shown
    assert "Cost:" in shown
    bare = Survey(
        unknown_survey().functions[-1:], Site(0, 0, False), Machine(HEAD, None, HEAD, absent=True)
    )
    assert "This install has no worker machine." in render(
        facts_for(survey=bare, plan=Plan({}, {}))
    )


def test_a_screen_has_only_the_changes_that_are_left() -> None:
    done = survey(behind=False)
    facts = Facts("1", "r", None, "c", HEAD, Plan({}, {}), done)
    assert changes(facts) == []
    stale = Survey(
        (function("api", "2", current=False), *survey(behind=False).functions[:2]),
        survey(behind=False).site,
        Machine(BASE, None, HEAD),
    )
    lines = changes(Facts("1", "r", None, "c", HEAD, Plan({}, {}), stale))
    assert [line.split()[0] for line in lines] == ["Packages", "Worker", "API"]


def test_a_part_that_is_behind_is_said_plainly() -> None:
    lines = readback(survey(behind=True), HEAD)
    assert lines[0] == f"Now, against commit {HEAD[:12]}:"
    assert lines[1] == "  Token function      BEHIND, runs an unknown commit"
    assert lines[5] == "  Dashboard           BEHIND, needs 3 files uploaded and 1 file removed"
    assert lines[6] == f"  Worker release      BEHIND, takes {BASE[:12]} at its next start"
    assert lines[7] == f"  Settings file       BEHIND, records release {BASE[:12]}"
    assert lines[-1] == (
        f"7 parts behind {HEAD[:12]}: token function relay-github-token, lifecycle function "
        "relay-lifecycle, notify function relay-notify, api relay-api, dashboard, worker "
        "release, settings file. Run `uv run relay cloud update` again."
    )


def test_a_part_that_is_current_is_read_back_with_what_the_machine_ran() -> None:
    lines = readback(survey(behind=False), HEAD)
    assert lines == [
        f"Now, against commit {HEAD[:12]}:",
        f"  Token function      at {HEAD[:12]}",
        f"  Lifecycle function  at {HEAD[:12]}",
        f"  Notify function     at {HEAD[:12]}",
        f"  API                 at {HEAD[:12]}",
        "  Dashboard           current",
        f"  Worker release      {HEAD[:12]}, from its next start; its loop last ran {BASE[:12]}",
        f"Everything is at {HEAD[:12]}, except that the worker machine takes it at its next start.",
    ]
    assert behind(survey(behind=False), HEAD) == []


def test_a_current_function_that_fails_its_check_says_what_to_do_and_never_run_update() -> None:
    base = function("broker", "2", current=True)
    broken = Function(
        base.part, base.name, base.served, True, False, "it raised an error", HEAD, HEAD
    )
    found = Survey((broken,), Site(0, 0, False), Machine(HEAD, None, HEAD))
    lines = readback(found, HEAD)
    assert lines[1] == "  Token function      FAILING its check: it raised an error"
    assert behind(found, HEAD) == []
    assert lines[-1] == (
        "The token function runs this commit but fails its check: it raised an error. Its logs "
        "are in /aws/lambda/relay-github-token. Run `uv run relay cloud update` again when a fix "
        "is on main, or check out an earlier commit and run `uv run relay cloud update "
        "--allow-older`."
    )
    assert "aws lambda" not in "\n".join(lines)
    assert "Everything is at" not in "\n".join(lines)


def test_a_part_that_is_behind_never_also_fails_and_one_that_could_not_be_asked_is_not_failing() -> (
    None
):
    base = function("api", "1", current=False)
    behind_and_wrong = Function(base.part, base.name, base.served, False, False, "x", None, HEAD)
    found = Survey((behind_and_wrong,), Site(0, 0, False), Machine(HEAD, None, HEAD))
    text = "\n".join(readback(found, HEAD))
    assert "BEHIND" in text
    assert "fails its check" not in text
    assert "FAILING" not in text
    unasked = Function(
        base.part,
        base.name,
        lambdas.Served("2", SHA),
        True,
        False,
        None,
        HEAD,
        HEAD,
        "I couldn't reach /health (URLError)",
    )
    lines = readback(Survey((unasked,), Site(0, 0, False), Machine(HEAD, None, HEAD)), HEAD)
    assert (
        lines[1] == "  API                 couldn't be checked: I couldn't reach /health (URLError)"
    )
    assert lines[-1] == (
        "The API could not be checked: I couldn't reach /health (URLError). Run "
        "`uv run relay cloud update` again to check it again."
    )
    assert "FAILING" not in "\n".join(lines)


def test_the_command_takes_the_flags_it_documents() -> None:
    plain = help_of("update")
    for flag in ("--profile", "--region", "--name-prefix", "--allow-older"):
        assert flag in plain
    assert "--email" not in plain


def test_a_function_is_current_by_its_code_or_by_the_commit_its_code_was_built_from() -> None:
    assert commits.is_current(SHA, SHA, None, HEAD)
    assert commits.is_current(SHA, SHA, BASE, HEAD)
    assert commits.is_current(OTHER, SHA, HEAD, HEAD)
    assert not commits.is_current(OTHER, SHA, None, HEAD)
    assert not commits.is_current(OTHER, SHA, BASE, HEAD)


NOW = datetime(2026, 12, 8, tzinfo=UTC)


def test_the_commit_file_keeps_the_newer_commit_for_the_same_code(
    history: dict[str, str],
) -> None:
    root = Path(history["root"])

    def newer(held: str, new: str) -> bool:
        return commits._newer(Checkout(root), {}, held, new)

    held = [{"sha": "x", "commit": history["b"], "at": ""}]
    forward = commits._merge(held, {"x": history["c"]}, set(), newer, NOW)
    assert [e["commit"] for e in forward] == [history["c"]]
    backward = commits._merge(forward, {"x": history["b"]}, set(), newer, NOW)
    assert [e["commit"] for e in backward] == [history["c"]]
    unknown = commits._merge(forward, {"x": "0" * 40}, set(), newer, NOW)
    assert [e["commit"] for e in unknown] == [history["c"]]


def test_the_commit_file_keeps_fifty_entries_and_never_drops_a_live_or_added_one() -> None:
    held = [{"sha": f"s{i}", "commit": HEAD, "at": ""} for i in range(commits.KEEP)]
    merged = commits._merge(held, {"new": HEAD}, {"s0", "s1"}, lambda a, b: False, NOW)
    kept = [e["sha"] for e in merged]
    assert len(kept) == commits.KEEP
    assert {"s0", "s1", "new"} <= set(kept)
    assert "s2" not in kept


def test_up_says_which_parts_are_from_another_commit_and_what_to_run() -> None:
    late = [p for p in FUNCTIONS if p.resource in ("api", "notify")]
    said = commits.say_late(late, HEAD, "https://example.test/")
    assert said == (
        "relay is set up at https://example.test/, but the notify function and API run another "
        f"commit than {HEAD[:12]}, which is the commit this checkout is at. I changed nothing. "
        "Run `uv run relay cloud update` to bring every part to it."
    )
    refused = str(commits.refuse_adding_a_worker(late, HEAD))
    assert "`up` would add the worker" in refused
    assert (
        "Run `uv run relay cloud update` first, then run `uv run relay cloud up` again." in refused
    )


def test_a_settings_file_that_is_the_only_thing_behind_still_gets_its_row() -> None:
    done = survey(behind=False)
    only = Survey(done.functions, done.site, Machine(HEAD, None, BASE))
    shown = render(Facts("1", "r", None, "c", HEAD, Plan({}, {}), only))
    assert f"  Settings file       notes that the worker takes release {HEAD[:12]}" in shown
    assert "your keys, GitHub App and answers stay as they are" in shown


def test_a_function_that_fails_or_could_not_be_checked_is_named_before_the_yes() -> None:
    broken = function("broker", "2", current=True)
    broken = Function(
        broken.part, broken.name, broken.served, True, False, "it raised an error", HEAD, HEAD
    )
    silent = function("notify", "2", current=True)
    silent = Function(
        silent.part,
        silent.name,
        silent.served,
        True,
        False,
        None,
        HEAD,
        HEAD,
        "I couldn't invoke it",
    )
    moving = function("api", "1", current=False)
    found = Survey((broken, silent, moving), Site(0, 0, False), Machine(HEAD, None, HEAD))
    shown = render(Facts("1", "r", None, "c", HEAD, Plan({}, {}), found))
    assert (
        "The token function runs this commit but fails its check (it raised an error). This "
        "update won't repair it."
    ) in shown
    assert (
        "The notify function could not be checked (I couldn't invoke it). This update won't "
        "change that."
    ) in shown
    assert "  API                 commit unknown -> " in shown


def test_an_unknown_cost_is_not_called_no_cost() -> None:
    odd = Plan({"aws_odd_thing.x": ("update",)}, {"aws_odd_thing.x": "aws_odd_thing"}, {}, {})
    shown = render(Facts("1", "r", None, "c", HEAD, odd, survey(behind=True)))
    assert "This adds no monthly cost." not in shown
    assert "Cost not known for: aws_odd_thing." in shown
    quiet = render(Facts("1", "r", None, "c", HEAD, Plan({}, {}), survey(behind=True)))
    assert "This adds no monthly cost." in quiet


def test_a_check_that_fails_twice_and_then_passes_is_a_pass() -> None:
    lam = boto3.client(
        "lambda", region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x"
    )
    with Stubber(lam) as stub:
        for _ in range(2):
            stub.add_client_error("get_function_configuration", "TooManyRequestsException")
        stub.add_response(
            "get_function_configuration", {"State": "Active", "LastUpdateStatus": "Successful"}
        )
        assert lambdas.checked(lam, "notify", "relay-notify", None, pause=0) is None
        stub.assert_no_pending_responses()
    with Stubber(lam) as stub:
        for _ in range(3):
            stub.add_client_error("get_function_configuration", "TooManyRequestsException")
        with pytest.raises(lambdas.UnaskedError, match="TooManyRequestsException"):
            lambdas.checked(lam, "notify", "relay-notify", None, pause=0)


def test_the_addresses_row_has_its_label_in_the_left_column() -> None:
    plan = Plan({}, {}, moved=126)
    rows = render(facts_for(plan=plan)).splitlines()
    row = next(line for line in rows if line.startswith("  Addresses"))
    assert row.startswith("  Addresses           126 resources move to the layout of")
    assert "Addresses: " not in render(facts_for(plan=plan))
    assert render(facts_for(plan=Plan({}, {}, moved=1))).count("1 resource move to") == 1
