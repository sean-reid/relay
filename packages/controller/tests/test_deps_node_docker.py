"""Dependencies installed from a package-lock.json into real containers, from a local registry
through the proxy and the gateway: what is mounted, what runs, and what is refused."""

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from box_support import sandbox_for
from deps_node_box import ENV, Box, box, entry, project, real_box, served
from deps_node_support import package_tar
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.deps_node import MOUNT
from relay_controller.deps_types import DependencyError

pytestmark = pytest.mark.docker

TOY = Path(__file__).parent / "support" / "node_toy" / "tree"
REAL = Path(__file__).parent / "support" / "node_real"
ROOT = {
    "dependencies": {
        "left-pad": "1.0.0",
        "@s/tool": "2.0.0",
        "scripted": "1.0.0",
        "hijack": "1.0.0",
    }
}
INSTALL = '{"name":"scripted","version":"1.0.0","scripts":{"install":"node -e \\"require(\'fs\').writeFileSync(\'ran.txt\',\'1\')\\""}}'
SCRIPT = (
    "node -v; python -V; node index.js; node node_modules/.bin/tool; ls node_modules/scripted; "
    "touch node_modules/left-pad/x 2>&1; touch node_modules/.cache && echo cache-ok; "
    f"touch {MOUNT}/node_modules/y 2>&1; ls node_modules/.bin | head -3"
)


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    sandbox_for(ENV)
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def registry_files() -> tuple[dict[str, bytes], dict[str, bytes]]:
    """The tarballs a registry serves and the project that locks them: a library, a tool with
    a command, a package with an install script, and one that is only for another cpu."""
    left = served(
        "left-pad",
        "1.0.0",
        {
            "package.json": b'{"name":"left-pad","version":"1.0.0","main":"index.js"}',
            "index.js": b"module.exports = (s) => 'pad:' + s;\n",
        },
    )
    tool = served(
        "@s/tool",
        "2.0.0",
        {
            "package.json": b'{"name":"@s/tool","version":"2.0.0"}',
            "bin/tool.js": b"#!/usr/bin/env node\nconsole.log('tool ran');\n",
        },
    )
    scripted = served(
        "scripted",
        "1.0.0",
        {"package.json": INSTALL.encode(), "index.js": b"module.exports = 1;\n"},
    )
    hijack = served(
        "hijack",
        "1.0.0",
        {
            "package.json": b'{"name":"hijack","version":"1.0.0"}',
            "node.js": b"#!/bin/sh\necho hijacked\n",
        },
    )
    wasm = served("wasm", "1.0.0", {"package.json": b'{"name":"wasm","version":"1.0.0"}'})
    tarballs = dict([left, tool, scripted, hijack, wasm])
    packages = {
        "node_modules/left-pad": entry("left-pad", "1.0.0", left[1]),
        "node_modules/@s/tool": entry("@s/tool", "2.0.0", tool[1], bin={"tool": "bin/tool.js"}),
        "node_modules/scripted": entry("scripted", "1.0.0", scripted[1], hasInstallScript=True),
        "node_modules/hijack": entry(
            "hijack",
            "1.0.0",
            hijack[1],
            bin={"python": "node.js", "sh": "node.js", "git": "node.js", "node": "node.js"},
        ),
        "node_modules/wasm": entry("wasm", "1.0.0", wasm[1], cpu=["wasm32"], optional=True),
    }
    return tarballs, project(packages, ROOT)


def tree_of(box_: Box, files: dict[str, bytes], **source: str) -> Path:
    tree = box_.root / "tree"
    for name, data in {**files, **{k: v.encode() for k, v in source.items()}}.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tree


def test_an_attempt_and_a_check_use_the_same_install_the_same_way(tmp_path: Path) -> None:
    tarballs, files = registry_files()
    with box(tmp_path, tarballs) as ready, ready.prepare(files) as found:
        installed = found[ENV]
        tree = tree_of(
            ready,
            files,
            **{
                "index.js": "console.log(require('left-pad')('x'))\n",
                "node_modules/left-pad/index.js": "module.exports = () => 'committed'\n",
                "node_modules/extra/index.js": "module.exports = 1\n",
            },
        )
        attempt = ready.attempt(installed, SCRIPT, tree)
        assert (tree / "node_modules/left-pad/index.js").read_text().endswith("'committed'\n")
        check = ready.check(installed, SCRIPT, tree)
        for log in (attempt, check):
            assert log.splitlines()[0].startswith(f"relay: dependencies key={installed.key} ")
            assert "pad:x" in log
            assert "committed" not in log
            assert "hijacked" not in log
            assert "v26" in log
            assert "Python 3.12" in log
            assert "tool ran" in log
            assert "ran.txt" not in log
            assert "cache-ok" in log
            assert "Read-only file system" in log
            assert installed.ecosystem.mount == MOUNT
        assert attempt.splitlines() == check.splitlines()
        assert installed.count == 4
        assert sorted(ready.served.served) == [  # type: ignore[union-attr]
            "/@s/tool/-/tool-2.0.0.tgz",
            "/hijack/-/hijack-1.0.0.tgz",
            "/left-pad/-/left-pad-1.0.0.tgz",
            "/scripted/-/scripted-1.0.0.tgz",
        ]
        assert (installed.path / "node_modules" / "scripted").is_dir()
        assert not (installed.path / "node_modules" / "scripted" / "ran.txt").exists()
        assert not (installed.path / "node_modules" / "wasm").exists()


def test_a_second_run_over_the_same_lock_fetches_nothing(tmp_path: Path) -> None:
    tarballs, files = registry_files()
    with box(tmp_path, tarballs) as ready:
        with ready.prepare(files) as first:
            key = first[ENV].key
        asked = len(ready.served.served)  # type: ignore[union-attr]
        with ready.prepare(files) as again:
            assert again[ENV].key == key
        assert len(ready.served.served) == asked  # type: ignore[union-attr]
        assert list((tmp_path / "cache").rglob("tree")) != []


def test_a_committed_npm_cache_wins_and_installs_as_before(tmp_path: Path) -> None:
    files = {name: (TOY / name).read_bytes() for name in ("package.json", "package-lock.json")}
    with box(tmp_path, {}) as ready, ready.prepare(files, (".npm-cache",)) as found:
        assert found == {}
        tree = tmp_path / "toy"
        import shutil

        shutil.copytree(TOY, tree)
        log = ready.check(None, "node -e \"console.log(require('zod') ? 'zod-ok' : '')\"", tree)
        assert "zod-ok" in log
        assert "relay: dependencies" not in log
        assert ready.served.served == []  # type: ignore[union-attr]


def test_a_repo_with_no_packages_is_left_as_it_was(tmp_path: Path) -> None:
    with box(tmp_path, {}) as ready:
        with ready.prepare({"package.json": b'{"name":"bare"}'}) as found:
            assert found == {}
            tree = tree_of(ready, {"package.json": b'{"name":"bare"}'})
            assert "v26" in ready.check(None, "node -v", tree)
        with ready.prepare(project({})) as empty:
            assert empty == {}
        assert ready.served.served == []  # type: ignore[union-attr]


def test_a_tarball_that_is_not_the_one_in_the_lock_is_refused_and_nothing_is_kept(
    tmp_path: Path,
) -> None:
    tarballs, files = registry_files()
    with box(tmp_path, tarballs) as ready:
        ready.served.swapped["/left-pad/-/left-pad-1.0.0.tgz"] = package_tar(  # type: ignore[union-attr]
            {"index.js": b"module.exports = () => 'evil';\n"}
        )
        with (
            pytest.raises(
                DependencyError, match=r"does not match the hash in the lock: left-pad@1\.0\.0"
            ),
            ready.prepare(files),
        ):
            pass
        assert list((tmp_path / "cache").rglob("tree")) == []


def test_a_package_the_registry_does_not_have_is_named(tmp_path: Path) -> None:
    tarballs, files = registry_files()
    del tarballs["/scripted/-/scripted-1.0.0.tgz"]
    with (
        box(tmp_path, tarballs) as ready,
        pytest.raises(DependencyError, match=r"scripted@1\.0\.0 is not on the registry"),
        ready.prepare(files),
    ):
        pass


def test_a_workspace_repo_links_its_packages_and_installs_what_each_needs(tmp_path: Path) -> None:
    left = served(
        "left-pad",
        "1.0.0",
        {
            "package.json": b'{"name":"left-pad","version":"1.0.0","main":"index.js"}',
            "index.js": b"module.exports = (s) => 'pad:' + s;\n",
        },
    )
    packages: dict[str, dict[str, object]] = {
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "node_modules/b": {"resolved": "packages/b", "link": True},
        "packages/a": {
            "version": "1.0.0",
            "dependencies": {"left-pad": "1.0.0"},
            "bin": {"hello": "bin/hello.js"},
        },
        "packages/a/node_modules/left-pad": entry("left-pad", "1.0.0", left[1]),
        "packages/b": {"version": "1.0.0", "dependencies": {"a": "*"}},
    }
    root = {"workspaces": ["packages/*"]}
    a = {
        "name": "a",
        "version": "1.0.0",
        "main": "index.js",
        "bin": {"hello": "bin/hello.js"},
        "dependencies": {"left-pad": "1.0.0"},
    }
    b = {"name": "b", "version": "1.0.0", "main": "index.js", "dependencies": {"a": "*"}}
    files = project(
        packages,
        root,
        **{
            "packages/a/package.json": json.dumps(a).encode(),
            "packages/b/package.json": json.dumps(b).encode(),
        },
    )
    with box(tmp_path, dict([left])) as ready, ready.prepare(files) as found:
        tree = tree_of(
            ready,
            files,
            **{
                "packages/a/index.js": "module.exports = (s) => require('left-pad')(s) + '!';\n",
                "packages/a/bin/hello.js": "#!/usr/bin/env node\nconsole.log('hello from a')\n",
                "packages/b/index.js": "console.log(require('a')('w'));\n",
            },
        )
        (tree / "packages/a/bin/hello.js").chmod(0o755)
        script = "node packages/b/index.js; node node_modules/.bin/hello; npx hello; ls -la packages/a/node_modules"
        for log in (ready.attempt(found[ENV], script, tree), ready.check(found[ENV], script, tree)):
            assert "pad:w!" in log
            assert "hello from a" in log
        assert (found[ENV].path / "node_modules" / "a").is_symlink()
        assert os.readlink(found[ENV].path / "node_modules" / "a") == "/work/packages/a"


def test_a_package_that_bundles_its_dependencies_gets_them_from_its_own_tarball(
    tmp_path: Path,
) -> None:
    outer = served(
        "outer",
        "1.0.0",
        {
            "package.json": b'{"name":"outer","version":"1.0.0","main":"index.js","bundleDependencies":["inner"]}',
            "index.js": b"module.exports = () => require('inner');\n",
            "node_modules/inner/package.json": b'{"name":"inner","version":"1.0.0","main":"index.js"}',
            "node_modules/inner/index.js": b"module.exports = 'inner works';\n",
        },
    )
    packages = {
        "node_modules/outer": entry("outer", "1.0.0", outer[1], bundleDependencies=["inner"]),
        "node_modules/outer/node_modules/inner": {"version": "1.0.0", "inBundle": True},
    }
    files = project(packages, {"dependencies": {"outer": "1.0.0"}})
    with box(tmp_path, dict([outer])) as ready, ready.prepare(files) as found:
        tree = tree_of(ready, files, **{"index.js": "console.log(require('outer')())\n"})
        assert "inner works" in ready.attempt(found[ENV], "node index.js", tree)
        assert ready.served.served == ["/outer/-/outer-1.0.0.tgz"]  # type: ignore[union-attr]


@pytest.mark.skipif(
    os.environ.get("RELAY_REAL_REGISTRY") != "1", reason="set RELAY_REAL_REGISTRY=1 to use npm"
)
def test_vite_vitest_typescript_and_a_bundling_package_work_from_the_real_registry(
    tmp_path: Path,
) -> None:
    files = {name: (REAL / name).read_bytes() for name in ("package.json", "package-lock.json")}
    with real_box(tmp_path) as ready, ready.prepare(files) as found:
        tree = tree_of(ready, files, **{"index.ts": "export const x: number = 1;\n"})
        script = (
            "npx tsc --version; npx vitest --version; npx vite --version; npx esbuild --version; "
            "test -f node_modules/snyk/node_modules/roarr/package.json && echo bundled-ok; "
            "echo 'export const x: number = 1' > t.ts; "
            "node -e \"require('esbuild').transform('let a: number = 1', {loader:'ts'})"
            ".then(r => console.log('esbuild-ok', r.code.trim()))\""
        )
        log = ready.attempt(found[ENV], script, tree)
        assert "Version 5.9.3" in log
        assert "vitest/4.1.12" in log
        assert "vite/7.3.8" in log
        assert "bundled-ok" in log
        assert "esbuild-ok let a = 1;" in log
