"""The browser list a locked playwright-core makes, the hashes kept for each build, and the cost
of the environment that runs them."""

import contextlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from relay_controller import deps_browsers
from relay_controller.admission import cost_of_environments
from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.deps_browsers import RECORD
from relay_controller.deps_cache import Cache
from relay_controller.deps_node import NODE, NODE_BROWSER
from relay_controller.deps_types import Chosen, DependencyError, Installed

BROWSERS = {
    "browsers": [
        {"name": "chromium", "revision": "1260", "browserVersion": "161.0.8219.4"},
        {"name": "chromium-headless-shell", "revision": "1260", "browserVersion": "161.0.8219.4"},
        {"name": "firefox", "revision": "1590", "browserVersion": "163.0"},
        {"name": "webkit", "revision": "2410", "browserVersion": "27.2"},
    ]
}


def made(
    platform: str = "linux/x86_64", version: str = "1.66.1", browsers: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    return deps_browsers.entries(
        json.dumps(browsers or BROWSERS).encode(),
        json.dumps({"name": "playwright-core", "version": version}).encode(),
        platform,
    )


def test_only_the_chromium_builds_are_listed_with_the_url_playwright_makes() -> None:
    found = made()
    assert [(e["name"], e["dir"]) for e in found] == [
        ("chromium", "chromium-1260"),
        ("chromium-headless-shell", "chromium_headless_shell-1260"),
    ]
    assert [e["url"] for e in found] == [
        "https://cdn.playwright.dev/builds/cft/161.0.8219.4/linux64/chrome-linux64.zip",
        "https://cdn.playwright.dev/builds/cft/161.0.8219.4/linux64/"
        "chrome-headless-shell-linux64.zip",
    ]
    assert [e["executable"] for e in found] == [
        "chrome-linux64/chrome",
        "chrome-headless-shell-linux64/chrome-headless-shell",
    ]


def test_the_arm_build_has_its_own_folder_and_archive_names() -> None:
    found = made("linux/aarch64")
    assert [e["url"] for e in found] == [
        "https://cdn.playwright.dev/builds/cft/161.0.8219.4/linux-arm64/chrome-linux-arm64.zip",
        "https://cdn.playwright.dev/builds/cft/161.0.8219.4/linux-arm64/"
        "chrome-headless-shell-linux-arm64.zip",
    ]
    assert found[0]["executable"] == "chrome-linux-arm64/chrome"


def test_a_playwright_older_than_the_layout_relay_knows_is_refused_with_its_version() -> None:
    with pytest.raises(DependencyError, match=r"playwright-core 1\.60\.0 is older than 1\.63\.0"):
        made(version="1.60.0")


def test_a_revision_override_on_linux_is_refused() -> None:
    browsers = {
        "browsers": [
            {
                "name": "chromium",
                "revision": "1260",
                "browserVersion": "161.0.8219.4",
                "revisionOverrides": {"debian13-x64": "1100"},
            }
        ]
    }
    with pytest.raises(DependencyError, match="overrides the chromium revision on Linux"):
        made(browsers=browsers)


def test_a_platform_that_is_not_linux_is_refused() -> None:
    with pytest.raises(DependencyError, match="linux/x86_64 and linux/aarch64"):
        made("darwin/arm64")


def test_a_list_that_is_not_what_relay_makes_is_not_resolved() -> None:
    text = deps_browsers.render(made()).text
    chosen = deps_browsers.chosen_for(
        json.dumps(BROWSERS).encode(),
        json.dumps({"version": "1.66.1"}).encode(),
        "linux/x86_64",
    )[0]
    assert deps_browsers.resolve(chosen, text).text == text
    forged = text.replace("cdn.playwright.dev", "example.test")
    with pytest.raises(DependencyError, match="does not make"):
        deps_browsers.resolve(Chosen("playwright", text=forged), forged)


def test_the_first_download_of_a_build_is_kept_and_the_same_hash_is_accepted_again(
    tmp_path: Path,
) -> None:
    record = tmp_path / deps_browsers.RECORD
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "a" * 64)
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "a" * 64)
    assert json.loads(record.read_text()) == {"chromium-1260-161.0.8219.4-x86_64": "a" * 64}


def test_another_hash_for_a_recorded_build_is_refused_and_does_not_replace_the_first(
    tmp_path: Path,
) -> None:
    record = tmp_path / deps_browsers.RECORD
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "a" * 64)
    with pytest.raises(DependencyError, match="first download had " + "a" * 64):
        deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "b" * 64)
    assert json.loads(record.read_text()) == {"chromium-1260-161.0.8219.4-x86_64": "a" * 64}


def test_a_build_with_another_revision_or_architecture_is_a_new_build(tmp_path: Path) -> None:
    record = tmp_path / deps_browsers.RECORD
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "a" * 64)
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-aarch64", "b" * 64)
    deps_browsers.trust(record, "chromium-1261-161.0.8219.5-x86_64", "c" * 64)
    assert len(json.loads(record.read_text())) == 3


def test_the_record_survives_a_prune_that_removes_every_entry(tmp_path: Path) -> None:
    cache = Cache(tmp_path, max_bytes=0)
    record = tmp_path / deps_browsers.RECORD
    deps_browsers.trust(record, "chromium-1260-161.0.8219.4-x86_64", "a" * 64)
    work = tmp_path / "tmp" / "key.1"
    work.mkdir()
    (work / "tree").mkdir()
    (work / "tree" / "file").write_text("x")
    cache.commit("key", work, {"digest": "d", "count": 1, "bytes": 10, "files": {}})
    assert cache.prune() == 1
    assert json.loads(record.read_text()) == {"chromium-1260-161.0.8219.4-x86_64": "a" * 64}


def zipped(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("chrome-linux64/chrome", text * 2000)
    return buffer.getvalue()


def fetched_with(tmp_path: Path, first: bytes, second: bytes) -> Path:
    fetched = tmp_path / "fetched"
    fetched.mkdir(exist_ok=True)
    (fetched / "chromium-1260.zip").write_bytes(first)
    (fetched / "chromium_headless_shell-1260.zip").write_bytes(second)
    return fetched


def test_a_fetched_archive_is_checked_against_the_record_and_nothing_is_kept_until_accepted(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.json"
    resolved = deps_browsers.render(made())
    fetched = fetched_with(tmp_path, zipped("one"), zipped("two"))
    assert deps_browsers.verify_in(record, resolved, fetched) == 2
    assert not record.exists()
    deps_browsers.accept_in(record, tmp_path / "kept", resolved, fetched)
    assert len(json.loads(record.read_text())) == 2
    (fetched / "chromium-1260.zip").write_bytes(zipped("changed"))
    with pytest.raises(DependencyError, match=r"chromium-1260-161\.0\.8219\.4-x86_64"):
        deps_browsers.verify_in(record, resolved, fetched)
    (fetched / "chromium-1260.zip").write_bytes(zipped("one"))
    (fetched / "extra.zip").write_bytes(b"x")
    with pytest.raises(DependencyError, match="not a browser the lock names"):
        deps_browsers.verify_in(record, resolved, fetched)


def test_a_truncated_archive_leaves_no_record_and_a_later_good_download_is_accepted(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.json"
    resolved = deps_browsers.render(made())
    good = zipped("one")
    fetched = fetched_with(tmp_path, good[: len(good) // 2], zipped("two"))
    with pytest.raises(DependencyError, match="not a whole zip"):
        deps_browsers.verify_in(record, resolved, fetched)
    assert not record.exists()
    fetched = fetched_with(tmp_path, good, zipped("two"))
    assert deps_browsers.verify_in(record, resolved, fetched) == 2
    deps_browsers.accept_in(record, tmp_path / "kept", resolved, fetched)
    assert len(json.loads(record.read_text())) == 2


def test_a_missing_archive_is_refused(tmp_path: Path) -> None:
    fetched = tmp_path / "fetched"
    fetched.mkdir()
    (fetched / "chromium-1260.zip").write_bytes(zipped("one"))
    with pytest.raises(DependencyError, match="1 of the listed browsers were not downloaded"):
        deps_browsers.verify_in(tmp_path / "record.json", deps_browsers.render(made()), fetched)


def test_the_environment_with_a_browser_costs_more_to_admit_than_plain_node() -> None:
    plain = cost_of_environments(["node@26"])
    browser = cost_of_environments(["node@26-browser"])
    assert browser.memory > plain.memory
    assert browser.cpus >= plain.cpus
    assert NODE_BROWSER.environments == frozenset({"node@26-browser"})


def installed(path: Path, *also: Installed) -> Installed:
    return Installed(NODE_BROWSER, "key-one", "list-one", 3, path, "digest", also=also)


def test_an_install_with_a_companion_says_both_installs_at_the_top_of_a_log(tmp_path: Path) -> None:
    second = Installed(
        deps_browsers.ecosystem(tmp_path / RECORD, frozenset({"node@26-browser"})),
        "key-two",
        "list-two",
        2,
        tmp_path,
        "digest-two",
    )
    assert installed(tmp_path, second).lines() == (
        "relay: dependencies key=key-one list=list-one packages=3\n"
        "relay: dependencies key=key-two list=list-two packages=2\n"
    )
    assert installed(tmp_path).lines() == installed(tmp_path).line() + "\n"


def test_a_sandbox_with_the_companion_sets_the_browsers_path_and_keeps_its_own_variables(
    tmp_path: Path,
) -> None:
    second = Installed(
        deps_browsers.ecosystem(tmp_path / RECORD, frozenset({"node@26-browser"})),
        "key-two",
        "list-two",
        2,
        tmp_path,
        "digest-two",
    )
    sandbox = DockerSandbox("image:x", variables={"CI": "1"})
    plain = sandbox.with_dependencies(installed(tmp_path))
    both = sandbox.with_dependencies(installed(tmp_path, second))
    assert "PLAYWRIGHT_BROWSERS_PATH" not in plain._env({}, {})
    found = both._env({}, {})
    assert found["PLAYWRIGHT_BROWSERS_PATH"] == "/opt/relay-browsers"
    assert found["CI"] == "1"


def lock_text(path: str = "node_modules/playwright-core") -> str:
    entry = {"name": "playwright-core", "path": path, "url": "https://x.test/p.tgz"}
    return json.dumps(entry) + "\n"


def test_a_lock_without_playwright_core_adds_no_companion(tmp_path: Path) -> None:
    chosen = Chosen("npm", text='{"name":"left-pad","path":"node_modules/left-pad","url":"u"}\n')
    assert deps_browsers.playwright_inputs(chosen, tmp_path, "linux/x86_64") is None


def test_the_companion_reads_the_browsers_of_the_playwright_core_nearest_the_root(
    tmp_path: Path,
) -> None:
    for where, revision in (("node_modules", "1260"), ("app/node_modules", "9999")):
        base = tmp_path / where / "playwright-core"
        base.mkdir(parents=True)
        browsers = {"browsers": [{**BROWSERS["browsers"][0], "revision": revision}]}
        (base / "browsers.json").write_text(json.dumps(browsers))
        (base / "package.json").write_text('{"version": "1.66.1"}')
    text = lock_text("app/node_modules/playwright-core") + lock_text()
    found = deps_browsers.playwright_inputs(Chosen("npm", text=text), tmp_path, "linux/x86_64")
    assert found is not None
    chosen, files = found
    assert '"revision":"1260"' in str(chosen.text)
    assert set(files) == {"browsers.json"}


def test_a_locked_playwright_core_missing_from_the_install_is_a_dependency_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(DependencyError, match=r"has no browsers\.json and package\.json"):
        deps_browsers.playwright_inputs(Chosen("npm", text=lock_text()), tmp_path, "linux/x86_64")


def test_dependencies_make_no_companion_for_an_ecosystem_without_one(tmp_path: Path) -> None:
    deps = Dependencies(tmp_path / "cache", (NODE,))
    with contextlib.ExitStack() as stack:
        made = deps._companion(
            stack, DockerSandbox("image:x"), NODE, "node@26", "image", "linux/x86_64",
            Chosen("npm", text=""), tmp_path,
        )  # fmt: skip
    assert made == ()


def test_an_accepted_archive_is_kept_and_put_back_so_the_next_build_downloads_nothing(
    tmp_path: Path,
) -> None:
    record, kept = tmp_path / "record.json", tmp_path / "kept"
    resolved = deps_browsers.render(made())
    first = fetched_with(tmp_path, zipped("one"), zipped("two"))
    deps_browsers.accept_in(record, kept, resolved, first)
    assert sorted(path.name for path in kept.iterdir()) == [
        "chromium-1260-161.0.8219.4-x86_64.zip",
        "chromium-headless-shell-1260-161.0.8219.4-x86_64.zip",
    ]
    again = tmp_path / "again"
    again.mkdir()
    deps_browsers.reuse_in(kept, resolved, again)
    assert (again / "chromium-1260.zip").read_bytes() == zipped("one")
    assert (again / "chromium_headless_shell-1260.zip").read_bytes() == zipped("two")
    assert deps_browsers.verify_in(record, resolved, again) == 2


def test_a_newer_revision_replaces_the_kept_archive_of_the_older_one(tmp_path: Path) -> None:
    record, kept = tmp_path / "record.json", tmp_path / "kept"
    older = deps_browsers.render(made())
    deps_browsers.accept_in(record, kept, older, fetched_with(tmp_path, zipped("a"), zipped("b")))
    newer_browsers = {
        "browsers": [
            {**item, "revision": "1261", "browserVersion": "161.0.8219.5"}
            for item in BROWSERS["browsers"][:2]
        ]
    }
    newer = deps_browsers.render(made(browsers=newer_browsers))
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "chromium-1261.zip").write_bytes(zipped("c"))
    (fresh / "chromium_headless_shell-1261.zip").write_bytes(zipped("d"))
    deps_browsers.accept_in(record, kept, newer, fresh)
    assert sorted(path.name for path in kept.iterdir()) == [
        "chromium-1261-161.0.8219.5-x86_64.zip",
        "chromium-headless-shell-1261-161.0.8219.5-x86_64.zip",
    ]
