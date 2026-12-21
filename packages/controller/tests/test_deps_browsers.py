"""The browser list a locked playwright-core makes, the hashes kept for each build, and the cost
of the environment that runs them."""

import json
from pathlib import Path
from typing import Any

import pytest

from relay_controller import deps_browsers
from relay_controller.admission import cost_of_environments
from relay_controller.deps_cache import Cache
from relay_controller.deps_node import NODE_BROWSER
from relay_controller.deps_types import Chosen, DependencyError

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


def test_a_fetched_archive_is_checked_against_the_record_and_nothing_else_is_accepted(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.json"
    resolved = deps_browsers.render(made())
    fetched = tmp_path / "fetched"
    fetched.mkdir()
    (fetched / "chromium-1260.zip").write_bytes(b"one")
    (fetched / "chromium_headless_shell-1260.zip").write_bytes(b"two")
    assert deps_browsers.verify_in(record, resolved, fetched) == 2
    (fetched / "chromium-1260.zip").write_bytes(b"changed")
    with pytest.raises(DependencyError, match=r"chromium-1260-161\.0\.8219\.4-x86_64"):
        deps_browsers.verify_in(record, resolved, fetched)
    (fetched / "chromium-1260.zip").write_bytes(b"one")
    (fetched / "extra.zip").write_bytes(b"x")
    with pytest.raises(DependencyError, match="not a browser the lock names"):
        deps_browsers.verify_in(record, resolved, fetched)


def test_a_missing_archive_is_refused(tmp_path: Path) -> None:
    fetched = tmp_path / "fetched"
    fetched.mkdir()
    (fetched / "chromium-1260.zip").write_bytes(b"one")
    with pytest.raises(DependencyError, match="1 of the listed browsers were not downloaded"):
        deps_browsers.verify_in(tmp_path / "record.json", deps_browsers.render(made()), fetched)


def test_the_environment_with_a_browser_costs_more_to_admit_than_plain_node() -> None:
    plain = cost_of_environments(["node@26"])
    browser = cost_of_environments(["node@26-browser"])
    assert browser.memory > plain.memory
    assert browser.cpus >= plain.cpus
    assert NODE_BROWSER.environments == frozenset({"node@26-browser"})
