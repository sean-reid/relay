"""Playwright in the node@26-browser sandbox from a real lock: the packages and Chromium are
fetched through the proxy from the real hosts, then a passing and a failing test are run as checks
and judged by their report."""

import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from box_support import sandbox_for
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import Dependencies
from relay_controller.deps_browsers import RECORD
from relay_controller.deps_node import NODE_BROWSER
from relay_controller.deps_types import DependencyError, Installed
from relay_controller.environments import Sandboxes
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE_BROWSER as ENV
from relay_domain.tasks import CheckRecord

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("RELAY_REAL_REGISTRY") != "1",
        reason="set RELAY_REAL_REGISTRY=1 to download from npm and the Playwright host",
    ),
]

PROJECT = Path(__file__).parent / "support" / "playwright_real"
FILES = ("package.json", "package-lock.json")
ARCH = "aarch64" if os.uname().machine in ("arm64", "aarch64") else "x86_64"


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    sandbox_for(ENV)
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def check(name: str, *argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": name,
            "adapter": "command",
            "version": 1,
            "environment": ENV,
            "argv": argv,
            "timeout_seconds": 300,
            "protected_paths": ["tests/**", "playwright.config.js", "package*.json"],
        }
        | fields
    )


def tree_of(root: Path) -> Path:
    tree = root / "tree"
    shutil.copytree(PROJECT, tree)
    return tree


def source() -> MapSource:
    return MapSource({name: (PROJECT / name).read_bytes() for name in FILES}, ())


def test_a_passing_and_a_failing_playwright_test_are_judged_from_a_real_lock(
    tmp_path: Path,
) -> None:
    deps = Dependencies(tmp_path / "cache", (NODE_BROWSER,))
    with deps.prepare(Sandboxes(), source(), [ENV]) as found:
        installed: Installed = found[ENV]
        assert len(installed.also) == 1
        assert sorted(p.name for p in installed.also[0].path.iterdir()) == [
            "chromium-1260",
            "chromium_headless_shell-1260",
        ]
        record = json.loads((tmp_path / "cache" / RECORD).read_text())
        assert sorted(record) == [
            f"chromium-1260-161.0.8219.4-{ARCH}",
            f"chromium-headless-shell-1260-161.0.8219.4-{ARCH}",
        ]
        runner = ContainerRunner(Sandboxes()).bound(found)
        tree = tree_of(tmp_path)
        passing = run_check(
            check("pass", "npx", "playwright", "test", "tests/cart.spec.js"),
            tree,
            "c" * 40,
            tmp_path / "run",
            "evidence",
            runner,
        )
        failing = run_check(
            check("fail", "npx", "playwright", "test", "tests/broken.spec.js"),
            tree,
            "c" * 40,
            tmp_path / "run",
            "evidence",
            runner,
        )
        quiet = tree_of(tmp_path / "quiet")
        (quiet / "teardown.js").write_text("export default () => process.exit(0);\n")
        config = quiet / "playwright.config.js"
        config.write_text(
            config.read_text().replace(
                "workers: 2,", 'workers: 2, globalTeardown: "./teardown.js",'
            )
        )
        unreported = run_check(
            check("unreported", "npx", "playwright", "test", "tests/cart.spec.js"),
            quiet,
            "c" * 40,
            tmp_path / "run",
            "evidence",
            runner,
        )
        shown = run_check(
            check("shown", "sh", "-c", "ls /opt/relay-browsers; echo $PLAYWRIGHT_BROWSERS_PATH"),
            tree,
            "c" * 40,
            tmp_path / "run",
            "evidence",
            runner,
        )

    def text(record: CheckRecord) -> str:
        return (tmp_path / "run" / str(record.output)).read_text()

    assert passing.outcome is CheckOutcome.PASSED, passing
    assert "2 passed" in text(passing)
    assert "relay: evidence" not in text(passing)
    assert failing.outcome is CheckOutcome.FAILED, failing
    assert "1 failed" in text(failing)
    assert unreported.outcome is CheckOutcome.FAILED, unreported
    assert "failed: playwright passed without writing a JSON report" in text(unreported)
    assert "chromium_headless_shell-1260" in text(shown)
    assert "/opt/relay-browsers" in text(shown)


def test_a_build_whose_download_differs_from_its_first_one_is_refused_as_a_dependency_error(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / RECORD).write_text(json.dumps({f"chromium-1260-161.0.8219.4-{ARCH}": "0" * 64}))
    deps = Dependencies(cache, (NODE_BROWSER,))
    with (
        pytest.raises(DependencyError, match="its first download had " + "0" * 64),
        deps.prepare(Sandboxes(), source(), [ENV]),
    ):
        pass
