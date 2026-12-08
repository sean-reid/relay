"""What `update` decides and says, apart from the stand-in: that it covers every function relay
ships, how a commit compares to the install's, and its screens word for word."""

import base64
import hashlib
import re
from pathlib import Path

import pytest
from health_stand_in import Health
from typer.testing import CliRunner

from relay_cloud import ancestry, build, commits, lambdas, update
from relay_cloud.errors import CloudError
from relay_cloud.main import app
from relay_cloud.parts import API, BROKER, FUNCTIONS, SCRIPTS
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


def test_the_apis_health_answer_is_read_for_its_version() -> None:
    health = Health()
    try:
        assert lambdas.served_version(health.url) == "test"
        health.status = 500
        assert lambdas.served_version(health.url) is None
        url = health.url
    finally:
        health.stop()
    assert lambdas.served_version(url) is None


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
    with pytest.raises(CloudError) as older:
        update._require_forward(root, {}, history["c"], history["b"], False)
    text = str(older.value)
    assert f"which is older than {history['c'][:12]}" in text
    assert "I changed nothing." in text
    assert "`uv run relay-cloud update --allow-older`" in text
    update._require_forward(root, {}, history["c"], history["b"], True)
    update._require_forward(root, {}, history["b"], history["c"], False)
    update._require_forward(root, {}, history["b"], history["b"], False)


def test_a_commit_on_another_line_and_an_unknown_one_are_refused_in_their_own_words(
    history: dict[str, str],
) -> None:
    root = Path(history["root"])
    with pytest.raises(CloudError, match="on another line from"):
        update._require_forward(root, {}, history["c"], history["d"], False)
    with pytest.raises(CloudError, match="which this checkout does not hold"):
        update._require_forward(root, {}, "0" * 40, history["d"], False)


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
        part, names[resource], served, current, bool(more.get("pending")), None, HEAD, HEAD
    )


def survey(*, behind: bool, ran: str | None = BASE) -> Survey:
    items = tuple(
        function(p.resource, "2" if not behind else "1", current=not behind) for p in FUNCTIONS
    )
    site = Site(3 if behind else 0, 1 if behind else 0, False)
    machine = Machine(BASE if behind else HEAD, ran, BASE if behind else HEAD)
    return Survey(items, site, machine, "0.8.0")


def plan_with_one_update() -> Plan:
    return Plan(
        {"aws_lambda_function.lifecycle[0]": ("update",)},
        {"aws_lambda_function.lifecycle[0]": "aws_lambda_function"},
        {},
        {"aws_lambda_function.lifecycle[0]": ["environment"]},
    )


SCREEN = f"""
Account 123456789012, region us-west-2, using work (arn:aws:iam::123456789012:user/owner).

I will bring this install to commit {HEAD[:12]} of github.com/sean-reid/relay main. Every part moves to that one commit, and there is no option to leave one behind.
The worker's release is {BASE[:12]} now.

I will make these changes, in this order:
  1. Infrastructure: 0 to create, 1 to update in place, 0 to delete.
     Updates aws_lambda_function.lifecycle[0] (environment)
     The plan is applied against the packages in the state bucket, so I first upload the API package (21.0 MB) and the token function's package (26.0 MB) there, in parts.
  2. Token function relay-github-token: publish this commit's package (26.0 MB) as a new version and move its live alias from version 1 to it. I then ask it about a run that does not exist, which it must refuse, and which proves it reads the store. If it fails, I move the live alias back.
  3. Lifecycle function relay-lifecycle: publish this commit's package (21.0 MB) as a new version and move its live alias from version 1 to it. I then check that it is active and that its update went through. If it fails, I move the live alias back.
  4. Notify function relay-notify: publish this commit's package (21.0 MB) as a new version and move its live alias from version 1 to it. I then check that it is active and that its update went through. If it fails, I move the live alias back.
  5. API relay-api: publish this commit's package (21.0 MB) as a new version and move its live alias from version 1 to it. I then request /health, which must answer 200 with a version. If it fails, I move the live alias back, and the lifecycle and notify functions with it, since they run its package.
  6. Dashboard: upload 3 files and remove 1 file this build no longer has, then clear its cache.
  7. Worker release: set /relay/host/release to {HEAD[:12]}. It is {BASE[:12]} now.
  8. Settings: record release {HEAD[:12]} in the state bucket's settings file.

The token function and the lifecycle function read the manifest of a run, so they move before the API, which is the only way a manifest gets in. The notify function runs the API's package and goes with them. The dashboard follows. The worker's release goes last, so the machine never starts on a release that is newer than the functions it talks to.

I will not start, stop or replace the worker machine. It takes the new release the next time it starts, and a run in progress is not touched. The provider key, the GitHub App and the answers you gave `up` stay as they are.

Cost:
  While idle: nothing else in this plan bills by the hour or the month.
  Charged only for use: Lambda, per request and second of run time.

Nothing has been changed in AWS so far."""


def test_the_screen_before_the_yes_word_for_word() -> None:
    facts = Facts(
        "123456789012",
        "us-west-2",
        "work",
        "arn:aws:iam::123456789012:user/owner",
        HEAD,
        BASE,
        plan_with_one_update(),
        survey(behind=True),
        {API: 22_020_096, BROKER: 27_262_976},
    )
    assert render(facts) == SCREEN


def test_a_screen_has_only_the_changes_that_are_left() -> None:
    done = survey(behind=False)
    facts = Facts("1", "r", None, "c", HEAD, HEAD, Plan({}, {}), done, {API: 1, BROKER: 1})
    assert changes(facts) == []
    stale = survey(behind=False)
    stale = Survey(
        (function("api", "2", current=False), *stale.functions[:3]),
        stale.site,
        stale.machine,
    )
    stale = Survey(
        tuple(f for f in stale.functions if f.part.resource != "broker"),
        stale.site,
        Machine(BASE, None, HEAD),
    )
    lines = changes(
        Facts("1", "r", None, "c", HEAD, BASE, Plan({}, {}), stale, {API: 2, BROKER: 2})
    )
    assert [line.split(":")[0] for line in lines] == ["API relay-api", "Worker release"]


def test_a_part_that_is_behind_is_said_plainly() -> None:
    lines = readback(survey(behind=True), HEAD)
    assert lines[0] == f"What each part runs now, against commit {HEAD[:12]}:"
    assert lines[1] == (
        "  Token function relay-github-token: BEHIND. It serves version 1, code 010203040506, "
        "which is not this commit's package."
    )
    assert lines[5] == (
        "  Dashboard: BEHIND. It needs 3 files uploaded and 1 file removed to match this "
        "commit's build."
    )
    assert lines[6] == f"  Worker: BEHIND. It takes {BASE[:12]} at its next start, not this commit."
    assert lines[-1] == (
        f"7 parts behind {HEAD[:12]}: token function relay-github-token, lifecycle function "
        "relay-lifecycle, notify function relay-notify, api relay-api, dashboard, worker "
        "release, settings file. Run `uv run relay-cloud update` again."
    )


def test_a_part_that_is_current_is_read_back_with_what_the_machine_ran() -> None:
    lines = readback(survey(behind=False), HEAD)
    assert lines == [
        f"What each part runs now, against commit {HEAD[:12]}:",
        "  Token function relay-github-token: version 2, code 000102030405, this commit's package.",
        "  Lifecycle function relay-lifecycle: version 2, code 000102030405, this commit's package.",
        "  Notify function relay-notify: version 2, code 000102030405, this commit's package.",
        "  API relay-api: version 2, code 000102030405, this commit's package. /health reports version 0.8.0.",
        "  Dashboard: its files match this commit's build.",
        f"  Worker: it takes {HEAD[:12]}, this commit, at its next start.",
        f"    Its loop last ran {BASE[:12]}, which is behind this commit until the machine next starts.",
        f"Everything is at {HEAD[:12]}, except that the worker machine takes it at its next start.",
    ]
    assert behind(survey(behind=False), HEAD) == []


def test_a_function_that_fails_its_check_is_not_called_current() -> None:
    broken = function("broker", "2", current=True)
    broken = Function(
        broken.part, broken.name, broken.served, True, False, "it raised an error", HEAD, HEAD
    )
    lines = readback(Survey((broken,), Site(0, 0, False), Machine(HEAD, None, HEAD)), HEAD)
    assert lines[1] == (
        "  Token function relay-github-token: FAILING. version 2, code 000102030405, this "
        "commit's package, but it raised an error."
    )
    assert behind(Survey((broken,), Site(0, 0, False), Machine(HEAD, None, HEAD)), HEAD) == [
        "token function relay-github-token"
    ]


def test_the_command_takes_the_flags_it_documents() -> None:
    result = CliRunner().invoke(app, ["update", "--help"])
    assert result.exit_code == 0
    for flag in ("--profile", "--region", "--name-prefix", "--allow-older"):
        assert flag in result.output
    assert "--email" not in result.output


def test_a_function_is_current_by_its_code_or_by_the_commit_on_its_version() -> None:
    assert commits.is_current(SHA, SHA, None, HEAD)
    assert commits.is_current(OTHER, SHA, HEAD, HEAD)
    assert not commits.is_current(OTHER, SHA, None, HEAD)
    assert not commits.is_current(OTHER, SHA, BASE, HEAD)


def test_a_record_is_read_only_in_the_form_update_writes() -> None:
    assert commits.RECORD.match(commits.label(HEAD))
    assert commits.RECORD.match(commits.label(HEAD)).group(1) == HEAD  # type: ignore[union-attr]
    for text in ("", "relay abc", f"relay {HEAD} extra", f"other {HEAD}", HEAD):
        assert commits.RECORD.match(text) is None


def test_up_says_which_parts_are_from_another_commit_and_what_to_run() -> None:
    late = [p for p in FUNCTIONS if p.resource in ("api", "notify")]
    said = commits.say_late(late, HEAD, "https://example.test/")
    assert said == (
        "relay is set up at https://example.test/, but the notify function and API run another "
        f"commit than {HEAD[:12]}, which is the commit this checkout is at. I changed nothing. "
        "Run `uv run relay-cloud update` to bring every part to it."
    )
    refused = str(commits.refuse_adding_a_worker(late, HEAD))
    assert "`up` would add the worker" in refused
    assert (
        "Run `uv run relay-cloud update` first, then run `uv run relay-cloud up` again." in refused
    )
