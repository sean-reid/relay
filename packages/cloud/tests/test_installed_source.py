"""The deploy files of an installed wheel: where they are laid out, what is refused, and that a
checkout is read where it is."""

import gc
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from relay_cloud import (
    ancestry,
    checkout,
    commits,
    finish_outputs,
    forward,
    installed_source,
    module_record,
    sentences,
    sources,
    tools,
    update,
    worker_release,
)
from relay_cloud.errors import CloudError
from relay_cloud.installed_source import Installed
from relay_cloud.parts import STACK_FUNCTIONS
from relay_domain import installed
from repo_fixture import Repo, isolated_git

ROOT = Path(__file__).resolve().parents[3]
OLD, MINE, NEWER = "a" * 40, "b" * 40, "c" * 40
FILES = {
    "infra/platform/main.tf": "platform\n",
    "infra/relay/main.tf": "relay\n",
    "infra/relay/.hidden": "not in the digest\n",
    "scripts/package-api.sh": "#!/bin/sh\n",
}


def wheel(site: Path, files: dict[str, str] = FILES, **provenance: Any) -> Path:
    """The deploy data of an installed wheel, as build_dist records it."""
    data = site / "relay_cloud" / "_deploy"
    manifest = {}
    for name, text in files.items():
        target = data / "tree" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        manifest[name] = {
            "at": f"relay_cloud/_deploy/tree/{name}",
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "mode": 0o755 if name.endswith(".sh") else 0o644,
        }
    record = {
        "version": "1.4.0",
        "commit": MINE,
        "published": True,
        "dirty": False,
        "history": [MINE, OLD],
        "tags": {"v1.3.0": OLD},
        "files": manifest,
        **provenance,
    }
    (data / "provenance.json").write_text(json.dumps(record))
    return data


@pytest.fixture
def source(tmp_path: Path) -> Installed:
    return Installed(wheel(tmp_path / "site"), tmp_path / "relay-home")


def stamps(root: Path) -> dict[str, int]:
    return {str(p.relative_to(root)): p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}


def test_the_tree_is_laid_out_once_and_reused(source: Installed, tmp_path: Path) -> None:
    assert not (tmp_path / "relay-home").exists()
    source.ready()
    assert source.root.parent == tmp_path / "relay-home" / "cloud" / "source"
    assert source.root.name.startswith("1.4.0-")
    assert (source.infra("platform") / "main.tf").read_text() == "platform\n"
    assert (source.scripts / "package-api.sh").stat().st_mode & 0o111
    assert (tmp_path / "relay-home").stat().st_mode & 0o777 == 0o700
    first = stamps(source.root)
    Installed(tmp_path / "site" / "relay_cloud" / "_deploy", tmp_path / "relay-home").ready()
    assert stamps(source.root) == first


def trees(folder: Path) -> set[Path]:
    return {path for path in folder.iterdir() if not path.name.startswith(".")}


def test_another_build_gets_its_own_tree_and_the_old_one_goes_when_no_command_holds_it(
    tmp_path: Path,
) -> None:
    source = Installed(wheel(tmp_path / "site"), tmp_path / "relay-home")
    source.ready()
    old = source.root
    data = wheel(tmp_path / "next", {**FILES, "infra/relay/main.tf": "changed\n"}, version="1.5.0")
    upgraded = Installed(data, tmp_path / "relay-home")
    upgraded.ready()
    assert upgraded.root != old
    assert (upgraded.infra("relay") / "main.tf").read_text() == "changed\n"
    assert trees(upgraded.root.parent) == {old, upgraded.root}
    del source
    gc.collect()
    upgraded.ready()
    assert trees(upgraded.root.parent) == {upgraded.root}


def test_a_changed_file_in_the_tree_is_made_again(source: Installed) -> None:
    source.ready()
    (source.infra("platform") / "main.tf").write_text("edited by hand\n")
    source.ready()
    assert (source.infra("platform") / "main.tf").read_text() == "platform\n"


def test_a_damaged_installed_file_is_refused_and_leaves_no_tree(
    source: Installed, tmp_path: Path
) -> None:
    shutil.rmtree(tmp_path / "site" / "relay_cloud" / "_deploy" / "tree" / "infra" / "relay")
    with pytest.raises(CloudError, match="is damaged"):
        source.ready()
    assert trees(source.root.parent) == set()


def test_the_module_digest_is_over_the_modules_own_visible_files(source: Installed) -> None:
    line = f"main.tf {hashlib.sha256(b'relay' + bytes([10])).hexdigest()}"
    assert source.module_digest({}) == hashlib.sha256(line.encode()).hexdigest()


def test_the_wheels_history_says_how_a_commit_stands(source: Installed) -> None:
    assert source.relation({}, MINE, MINE) == ancestry.SAME
    assert source.relation({}, OLD, MINE) == ancestry.NEWER
    assert source.relation({}, "v1.3.0", MINE) == ancestry.NEWER
    assert source.relation({}, NEWER, MINE) == ancestry.UNKNOWN


@pytest.fixture
def as_wheel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installed, "from_wheel", lambda: True)
    monkeypatch.setattr(installed, "version_of", lambda member: "1.4.0")


def test_an_upgrade_and_the_same_version_are_allowed(source: Installed, as_wheel: None) -> None:
    for commit in (OLD, MINE):
        assert forward.require_forward(source, {}, {commit: ["API"]}, MINE, False, {}) == ((), ())


@pytest.mark.parametrize(
    ("versions", "theirs", "wanted"),
    [
        ({NEWER: "1.6.0"}, f"relay 1.6.0 (commit {NEWER[:12]})", "Install relay 1.6.0 or newer"),
        ({}, f"commit {NEWER[:12]}", "Install the newest relay release"),
    ],
)
def test_a_downgrade_is_refused_with_both_versions(
    source: Installed, as_wheel: None, versions: dict[str, str], theirs: str, wanted: str
) -> None:
    with pytest.raises(CloudError) as refused:
        forward.require_forward(source, {}, {NEWER: ["API"]}, MINE, False, versions)
    said = str(refused.value)
    assert f"The API runs {theirs}, and you have relay 1.4.0 (commit {MINE[:12]})" in said
    assert wanted in said
    assert "relay cloud update --allow-older`" in said
    assert "git" not in said
    assert "checkout" not in said
    assert forward.require_forward(source, {}, {NEWER: ["API"]}, MINE, True, versions) == (
        (),
        (("API", NEWER),),
    )


def test_a_build_with_uncommitted_files_or_an_unpublished_commit_is_refused(
    tmp_path: Path, as_wheel: None
) -> None:
    source = Installed(
        wheel(tmp_path / "site", dirty=True, published=False), tmp_path / "relay-home"
    )
    with pytest.raises(CloudError, match="differ from its commit"):
        source.require_clean({})
    with pytest.raises(CloudError, match="was not on relay's main branch"):
        source.require_published(MINE, "unused")


def test_a_missing_opentofu_is_named_with_what_it_is_for(source: Installed, tmp_path: Path) -> None:
    with pytest.raises(CloudError) as missing:
        source.require({"PATH": str(tmp_path)})
    said = str(missing.value)
    assert "It is OpenTofu, which makes and changes the AWS resources" in said
    assert "It is what builds the Lambda packages" in said
    assert not any(word in said for word in ("git", "node", "npm", "zip", "clone"))
    assert not source.root.exists()


def test_a_checkout_is_read_where_it_is_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = sources.find(tmp_path / "relay-home")
    assert isinstance(found, checkout.Checkout)
    assert (found.root, found.scripts) == (ROOT, ROOT / "scripts")
    assert found.programs == ("tofu", "node", "npm", "zip", "git", "uv")
    monkeypatch.setattr(tools, "require", lambda environ, names: None)
    found.require({})
    assert not (tmp_path / "relay-home").exists()


def test_an_installed_relay_is_found_before_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = wheel(tmp_path / "site")
    monkeypatch.setattr(installed_source, "packed_data", lambda: data)
    assert isinstance(sources.find(tmp_path / "relay-home"), Installed)


def test_a_checkout_marks_a_build_between_releases(tmp_path: Path) -> None:
    with isolated_git(tmp_path / "git-home"):
        (tmp_path / "git-home").mkdir()
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        repo.write("version.txt", "1.4.0\n")
        repo.commit("first")
        source = checkout.Checkout(repo.root)
        assert source.version({}) == f"1.4.0+g{source.head({})[:12]}"
        repo.git("tag", "v1.4.0")
        assert source.version({}) == "1.4.0"


def test_a_build_between_releases_is_called_by_what_it_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = wheel(tmp_path / "site", version="1.4.0+gbbbbbbbbbbbb")
    monkeypatch.setattr(installed, "from_wheel", lambda: True)
    monkeypatch.setattr(installed, "packed", lambda package, *parts: data)
    monkeypatch.setattr(installed, "version_of", lambda member: "1.4.0")
    assert sentences.here() == "relay 1.4.0+gbbbbbbbbbbbb"
    assert "to relay 1.4.0+gbbbbbbbbbbbb, which you have installed" in sentences.bringing(MINE)
    said = sentences.behind_install("API", NEWER, "1.4.0", MINE, "again")
    assert "you have relay 1.4.0+gbbbbbbbbbbbb (commit" in said


def test_a_stack_install_from_an_older_release_is_refused_before_the_module_is_compared(
    source: Installed, as_wheel: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The digest refusal tells the owner to apply this release's module, over the newer one."""
    names = {output: {"value": output} for output in STACK_FUNCTIONS.values()}
    outputs = {**names, "module_digest": {"value": "the newer module's"}}
    for name in ("read_source", "parse"):
        monkeypatch.setattr(finish_outputs, name, lambda *_: outputs)
    monkeypatch.setattr(finish_outputs, "check_forms", lambda *_: outputs)
    monkeypatch.setattr(finish_outputs, "check_account", lambda *_: None)
    monkeypatch.setattr(module_record, "read", lambda *_: object())
    monkeypatch.setattr(commits, "load", lambda *_: {})
    monkeypatch.setattr(commits, "recorded", lambda *_: {"api": NEWER})
    monkeypatch.setattr(commits, "versions", lambda *_: {NEWER: "1.6.0"})
    monkeypatch.setattr(worker_release, "read", lambda ssm: NEWER)
    options = update.Options(None, None, "relay", False, "outputs.json")
    seen: Any = SimpleNamespace(
        bucket=SimpleNamespace(name="state"), account="123456789012", prefix="relay"
    )
    connection: Any = SimpleNamespace(region="us-west-2", client=lambda service: None)
    with pytest.raises(CloudError) as refused:
        update._of_stack(options, seen, connection, None, source, MINE, {})
    assert "runs relay 1.6.0" in str(refused.value)
    assert "?ref=" not in str(refused.value)
