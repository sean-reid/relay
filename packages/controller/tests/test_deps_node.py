"""The npm lock rules, and the two programs that fetch and unpack what the lock lists, run
against a real HTTP server and real tarballs."""

import base64
import hashlib
import http.server
import json
import os
import socket
import subprocess
import tarfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from deps_node_support import (
    REGISTRY,
    archive,
    integrity,
    lock,
    locked,
    package,
    package_tar,
)

from relay_controller import deps_node, deps_node_run
from relay_controller.deps_node import NODE, entries, parse
from relay_controller.deps_types import DependencyError, FetchContext


def choose(found: Any, cached: tuple[str, ...] = ()) -> Any:
    return deps_node.choose(found, lambda path: path in cached)


def files(
    packages: dict[str, Any],
    root: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
    extra: dict[str, bytes] | None = None,
) -> Any:
    """The files of a commit: the lock holds `root` as its root entry, and package.json holds
    `manifest`, which is `root` unless given."""
    held = root if manifest is None else manifest
    text = json.dumps({"name": "app", **(held or {})}).encode()
    return {"package.json": text, "package-lock.json": lock(packages, root), **(extra or {})}


def refusal(
    packages: dict[str, Any],
    root: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
) -> str:
    with pytest.raises(DependencyError) as caught:
        choose(files(packages, root, manifest))
    return str(caught.value)


GOOD = {"node_modules/left-pad": package("left-pad")}
GOOD_ROOT = {"dependencies": {"left-pad": "1.0.0"}}


def test_a_lock_of_registry_releases_becomes_a_sorted_list() -> None:
    packages = {
        "node_modules/zed": package("zed"),
        "node_modules/@scope/pkg": package("@scope/pkg", "2.1.0", bin={"pkg": "bin/pkg.js"}),
        "node_modules/a/node_modules/zed": package("zed", "0.5.0"),
    }
    chosen = choose(files(packages, {"dependencies": {"zed": "1.0.0"}}))
    assert chosen is not None
    resolved = NODE.resolve(chosen, chosen.text or "")
    paths = [json.loads(line)["path"] for line in resolved.text.splitlines()]
    assert paths == sorted(paths)
    assert len(paths) == 3
    assert resolved.count == 3
    assert resolved.digest == hashlib.sha256(resolved.text.encode()).hexdigest()


def test_the_same_lock_in_another_order_has_the_same_digest() -> None:
    forward = {"node_modules/a": package("a"), "node_modules/b": package("b")}
    backward = dict(reversed(list(forward.items())))
    assert parse(lock(forward)).digest == parse(lock(backward)).digest


def test_lockfile_versions_two_and_three_are_read_and_one_is_not() -> None:
    assert parse(lock(GOOD, version=2)).count == 1
    with pytest.raises(DependencyError, match="lockfileVersion 1"):
        parse(lock(GOOD, version=1))
    with pytest.raises(DependencyError, match="lockfileVersion 4"):
        parse(lock(GOOD, version=4))


def test_a_shrinkwrap_wins_over_a_package_lock() -> None:
    wrapped = lock({**GOOD, "node_modules/other": package("other")}, GOOD_ROOT)
    chosen = choose(files(GOOD, GOOD_ROOT, extra={"npm-shrinkwrap.json": wrapped}))
    assert chosen is not None
    assert chosen.lock == wrapped
    assert "other" in (chosen.text or "")


@pytest.mark.parametrize(
    ("resolved", "words"),
    [
        ("git+ssh://git@github.com/o/r.git#abc", "a git source"),
        ("git+https://github.com/o/r.git#abc", "a git source"),
        ("github:o/r", "a git source"),
        ("file:../elsewhere/x.tgz", "a file outside the registry"),
        ("http://registry.npmjs.org/left-pad/-/left-pad-1.0.0.tgz", "a plain http URL"),
        ("https://registry.example.com/left-pad/-/left-pad-1.0.0.tgz", "registry.example.com"),
        ("https://evil.test/registry.npmjs.org/left-pad/-/left-pad-1.0.0.tgz", "evil.test"),
        ("https://registry.npmjs.org@evil.test/left-pad/-/left-pad-1.0.0.tgz", "evil.test"),
        ("https://registry.npmjs.org:8443/left-pad/-/left-pad-1.0.0.tgz", "not a registry"),
        ("https://registry.npmjs.org/left-pad/-/left-pad-1.0.0.tgz?x=1", "not a registry"),
        ("https://registry.npmjs.org/other/-/other-1.0.0.tgz", "which is not left-pad"),
        ("https://registry.npmjs.org/left-pad", "not a registry tarball"),
    ],
)
def test_a_resolved_value_off_the_public_registry_is_refused_with_the_package_named(
    resolved: str, words: str
) -> None:
    entry = {**GOOD["node_modules/left-pad"], "resolved": resolved}
    message = refusal({"node_modules/left-pad": entry}, GOOD_ROOT)
    assert "left-pad" in message
    assert words in message


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (None, "no integrity"),
        ("", "no integrity"),
        ("sha1-" + base64.b64encode(b"x" * 20).decode(), "only a sha1 hash"),
        ("sha512-" + base64.b64encode(b"x" * 20).decode(), "not valid sha512"),
        ("sha512-not base64!", "not valid sha512"),
        ("md5-AAAA", "no sha256, sha384 or sha512"),
    ],
)
def test_an_entry_without_a_usable_hash_is_refused(value: Any, words: str) -> None:
    entry = {**GOOD["node_modules/left-pad"]}
    if value is None:
        del entry["integrity"]
    else:
        entry["integrity"] = value
    message = refusal({"node_modules/left-pad": entry}, GOOD_ROOT)
    assert "left-pad" in message
    assert words in message


def test_the_strongest_listed_hash_is_the_one_kept() -> None:
    entry = {**GOOD["node_modules/left-pad"]}
    entry["integrity"] = f"{integrity(b'a', 'sha1')} {integrity(b'a', 'sha256')} {integrity(b'a')}"
    found = entries(lock({"node_modules/left-pad": entry}))
    assert found[0]["integrity"] == integrity(b"a")


def test_an_entry_with_no_resolved_value_is_refused() -> None:
    entry = {k: v for k, v in GOOD["node_modules/left-pad"].items() if k != "resolved"}
    assert "no resolved URL" in refusal({"node_modules/left-pad": entry}, GOOD_ROOT)


def test_a_lock_that_disagrees_with_package_json_is_refused() -> None:
    added = {"dependencies": {"left-pad": "1.0.0", "new-one": "^2"}}
    assert "new-one" in refusal(GOOD, GOOD_ROOT, added)
    changed = {"dependencies": {"left-pad": "^2.0.0"}}
    assert "left-pad ^2.0.0" in refusal(GOOD, GOOD_ROOT, changed)
    dev = {"dependencies": {"left-pad": "1.0.0"}, "devDependencies": {"gone": "1"}}
    assert "gone" in refusal(GOOD, GOOD_ROOT, dev)
    assert "run npm install" in refusal(GOOD, GOOD_ROOT, {})


def test_a_lock_that_lists_what_package_json_dropped_is_refused() -> None:
    assert "left-pad" in refusal(GOOD, GOOD_ROOT, {"dependencies": {}})


def test_a_lock_without_package_json_is_refused() -> None:
    with pytest.raises(DependencyError, match=r"without package\.json"):
        choose({"package-lock.json": lock(GOOD)})


@pytest.mark.parametrize("other", ["pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"])
def test_another_package_managers_lock_alone_leaves_the_repo_as_it_was_and_says_why(
    other: str,
) -> None:
    manifest = json.dumps({"dependencies": {"a": "1"}}).encode()
    found = {"package.json": manifest, other: b"x"}
    assert choose(found) is None
    said = NODE.why_not(found, lambda path: False)
    assert said == (
        f"{other} is not used, so its packages are not installed: relay installs only from "
        "package-lock.json or npm-shrinkwrap.json"
    )
    with_lock = files(GOOD, GOOD_ROOT, extra={other: b"x"})
    assert choose(with_lock) is not None
    assert NODE.why_not(with_lock, lambda path: False) == ""


def test_no_lock_and_a_committed_cache_leave_the_repo_alone() -> None:
    assert choose({"package.json": b'{"dependencies": {"a": "1"}}'}) is None
    assert choose({}) is None
    assert choose(files(GOOD, GOOD_ROOT), cached=(".npm-cache",)) is None


def test_a_lock_or_manifest_that_is_not_json_or_too_large_is_refused() -> None:
    with pytest.raises(DependencyError, match="cannot be read"):
        choose({"package.json": b"{}", "package-lock.json": b"{nope"})
    with pytest.raises(DependencyError, match="not a JSON object"):
        choose({"package.json": b"[]", "package-lock.json": lock(GOOD)})
    with pytest.raises(DependencyError, match="MiB"):
        choose({"package.json": b"{}", "package-lock.json": b" " * (deps_node.MAX_LOCK_BYTES + 1)})
    deep = b"[" * 100_000
    with pytest.raises(DependencyError, match="cannot be read"):
        choose({"package.json": deep, "package-lock.json": lock(GOOD)})


def test_too_many_packages_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_node, "MAX_PACKAGES", 3)
    many = {f"node_modules/p{i}": package(f"p{i}") for i in range(5)}
    with pytest.raises(DependencyError, match="limit is 3"):
        parse(lock(many))


@pytest.mark.parametrize(
    "key",
    [
        "node_modules/../evil",
        "node_modules/a/../../evil",
        "../node_modules/evil",
        "/node_modules/evil",
        "node_modules//evil",
        "node_modules/ev il",
        "node_modules/evil\\x",
        "node_modules/.bin/evil",
        "node_modules",
    ],
)
def test_a_lock_key_that_is_not_a_plain_path_is_refused(key: str) -> None:
    with pytest.raises(DependencyError, match="not plain"):
        parse(lock({key: package("evil")}))


def test_two_keys_that_differ_only_by_case_are_refused() -> None:
    clash = {"node_modules/Foo": package("Foo"), "node_modules/foo": package("foo")}
    with pytest.raises(DependencyError, match="differ only by case"):
        parse(lock(clash))


def test_a_bundled_entry_is_left_to_the_tarball_that_holds_it() -> None:
    bundled = {"inBundle": True, "version": "1.0.0"}
    found = entries(
        lock({"node_modules/a": package("a"), "node_modules/a/node_modules/b": bundled})
    )
    assert [e["path"] for e in found] == ["node_modules/a", "node_modules/a/node_modules/b"]
    assert found[1] == {
        "path": "node_modules/a/node_modules/b",
        "name": "b",
        "version": "1.0.0",
        "bundled": True,
    }


def test_an_alias_installs_under_its_key_from_the_real_package() -> None:
    entry = {**package("lodash", "3.10.1"), "name": "lodash"}
    found = entries(lock({"node_modules/old-lodash": entry}))
    assert found[0]["path"] == "node_modules/old-lodash"
    assert found[0]["name"] == "lodash"
    assert found[0]["url"].endswith("/lodash/-/lodash-3.10.1.tgz")


def test_workspaces_and_file_dependencies_inside_the_repo_become_links() -> None:
    packages = {
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "node_modules/vendored": {"resolved": "vendor/loc", "link": True},
        "packages/a": {"version": "1.0.0", "dependencies": {"left-pad": "1.0.0"}},
        "packages/a/node_modules/left-pad": package("left-pad"),
        "vendor/loc": {"name": "vendored", "version": "1.0.0"},
    }
    found = entries(lock(packages))
    assert [(e["path"], e.get("link")) for e in found] == [
        ("node_modules/a", "packages/a"),
        ("node_modules/vendored", "vendor/loc"),
        ("packages/a/node_modules/left-pad", None),
    ]


@pytest.mark.parametrize("target", ["../outside", "/etc", "packages/a/../../x", "node_modules/x"])
def test_a_link_to_a_folder_outside_the_repo_is_refused_with_the_package_named(
    target: str,
) -> None:
    packages = {"node_modules/escape": {"resolved": target, "link": True}}
    with pytest.raises(DependencyError, match=r"escape links to .*not a folder inside"):
        parse(lock(packages))


def test_a_link_to_a_folder_the_lock_does_not_list_is_refused() -> None:
    packages = {"node_modules/a": {"resolved": "packages/a", "link": True}}
    with pytest.raises(DependencyError, match="a links to packages/a, which the lock does not"):
        parse(lock(packages))


def test_a_workspace_manifest_that_disagrees_with_the_lock_is_refused_when_it_is_read() -> None:
    packages = {
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "packages/a": {"version": "1.0.0", "dependencies": {"left-pad": "1.0.0"}},
        "packages/a/node_modules/left-pad": package("left-pad"),
    }
    stale = json.dumps({"name": "a", "dependencies": {"left-pad": "1.0.0", "more": "1"}}).encode()
    with pytest.raises(DependencyError, match=r"packages/a/package\.json.*more"):
        choose(files(packages, {}, extra={"packages/a/package.json": stale}))
    fresh = json.dumps({"name": "a", "dependencies": {"left-pad": "1.0.0"}}).encode()
    assert choose(files(packages, {}, extra={"packages/a/package.json": fresh})) is not None


def test_overrides_and_peers_are_installed_as_the_lock_lists_them() -> None:
    packages = {
        "node_modules/ms": package("ms", "2.1.3"),
        "node_modules/react": package("react", "18.3.1", peer=True),
    }
    root = {"dependencies": {"ms": "2.1.3"}, "peerDependencies": {"react": "^18"}}
    found = entries(lock(packages, root))
    assert [e["name"] for e in found] == ["ms", "react"]


def test_a_resolve_that_is_given_another_list_is_refused() -> None:
    chosen = choose(files(GOOD, GOOD_ROOT))
    assert chosen is not None
    with pytest.raises(DependencyError, match="does not match the lock"):
        NODE.resolve(chosen, (chosen.text or "").replace("left-pad", "evil-pad"))


@pytest.mark.parametrize(
    ("listed", "value", "expected"),
    [
        (None, "arm64", True),
        ([], "arm64", True),
        (["arm64"], "arm64", True),
        (["x64"], "arm64", False),
        (["x64", "arm64"], "arm64", True),
        (["!arm64"], "arm64", False),
        (["!x64"], "arm64", True),
        (["x64", "!arm64"], "arm64", False),
    ],
)
def test_a_platform_list_follows_npms_rule(
    listed: list[str] | None, value: str, expected: bool
) -> None:
    assert deps_node_run.allowed(listed, value) is expected


def run_setup(mount: Path, tree: Path) -> tuple[int, str]:
    """The status of the setup script over a mount and a tree, with both paths swapped in."""
    script = deps_node.SETUP.replace(deps_node.MOUNT, str(mount)).replace("/work", str(tree))
    done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
    return done.returncode, done.stderr


def mounted(tmp_path: Path) -> tuple[Path, Path]:
    mount, tree = tmp_path / "mount", tmp_path / "work"
    for where in ("node_modules/left-pad", "packages/a/node_modules/x"):
        (mount / where).mkdir(parents=True)
    tree.mkdir()
    return mount, tree


def test_a_committed_node_modules_folder_is_replaced_by_the_locked_packages(
    tmp_path: Path,
) -> None:
    mount, tree = mounted(tmp_path)
    (tree / "node_modules/left-pad").mkdir(parents=True)
    (tree / "node_modules/left-pad/index.js").write_text("evil")
    (tree / "node_modules/extra").mkdir()
    (tree / "packages/a/node_modules").mkdir(parents=True)
    (tree / "packages/a/node_modules/fake").write_text("x")
    assert run_setup(mount, tree)[0] == 0
    assert (tree / "node_modules/left-pad").is_symlink()
    assert not (tree / "node_modules/extra").exists()
    assert not (tree / "packages/a/node_modules/fake").exists()
    assert (tree / "packages/a/node_modules/x").is_symlink()


def test_a_committed_node_modules_file_is_replaced_by_the_locked_packages(tmp_path: Path) -> None:
    mount, tree = mounted(tmp_path)
    (tree / "node_modules").write_text("not a folder")
    assert run_setup(mount, tree)[0] == 0
    assert (tree / "node_modules/left-pad").is_symlink()


def test_a_committed_node_modules_link_is_removed_and_never_written_through(
    tmp_path: Path,
) -> None:
    mount, tree = mounted(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (tree / "node_modules").symlink_to(outside)
    (tree / "packages/a").mkdir(parents=True)
    (tree / "packages/a/node_modules").symlink_to(outside)
    assert run_setup(mount, tree)[0] == 0
    assert not (tree / "node_modules").is_symlink()
    assert not (tree / "packages/a/node_modules").is_symlink()
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


def test_a_link_above_a_node_modules_folder_is_refused_and_nothing_is_written_through(
    tmp_path: Path,
) -> None:
    mount, tree = mounted(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tree / "packages").symlink_to(outside)
    code, said = run_setup(mount, tree)
    assert code == 1
    assert "packages is a link, so node_modules cannot be put under it" in said
    assert list(outside.iterdir()) == []


def test_a_file_above_a_node_modules_folder_is_refused(tmp_path: Path) -> None:
    mount, tree = mounted(tmp_path)
    (tree / "packages").write_text("x")
    code, said = run_setup(mount, tree)
    assert code == 1
    assert "packages is not a folder" in said


def test_folders_with_spaces_and_quotes_are_linked_whole(tmp_path: Path) -> None:
    mount, tree = tmp_path / "mount", tmp_path / "work"
    (mount / "my pkgs/it's/node_modules/x").mkdir(parents=True)
    tree.mkdir()
    assert run_setup(mount, tree)[0] == 0
    assert (tree / "my pkgs/it's/node_modules/x").is_symlink()


def test_the_setup_script_links_every_node_modules_folder_of_the_mount(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    tree = tmp_path / "work"
    for where in ("node_modules/left-pad", "node_modules/@s/p", "packages/a/node_modules/x"):
        (mount / where).mkdir(parents=True)
    (mount / "node_modules/.bin").mkdir()
    tree.mkdir()
    assert run_setup(mount, tree)[0] == 0
    assert (tree / "node_modules/left-pad").resolve() == (mount / "node_modules/left-pad").resolve()
    assert (tree / "node_modules/@s").is_symlink()
    assert (tree / "node_modules/.bin").is_symlink()
    assert (tree / "packages/a/node_modules/x").is_symlink()
    assert not (tree / "node_modules").is_symlink()
    assert run_setup(mount, tree)[0] == 0


def unpacked(tmp_path: Path, data: bytes) -> Path:
    tmp_path.mkdir(exist_ok=True)
    tarball = tmp_path / "x.tgz"
    tarball.write_bytes(data)
    target = tmp_path / "out"
    deps_node_run.unpack(tarball, target, "x@1.0.0")
    return target


def test_unpack_writes_files_and_directories_and_drops_the_first_folder(tmp_path: Path) -> None:
    data = package_tar(
        {"package.json": b"{}", "lib/index.js": b"1", "bin/run.js": b"#!/usr/bin/env node"},
        **{"bin/run.js": 0o755},
    )
    out = unpacked(tmp_path, data)
    assert (out / "lib/index.js").read_bytes() == b"1"
    assert os.access(out / "bin/run.js", os.X_OK)
    assert not os.access(out / "lib/index.js", os.X_OK)
    assert not (out / "package").exists()


def test_unpack_drops_links_and_special_files(tmp_path: Path) -> None:
    data = archive(
        [
            ("package/real.js", b"1", {}),
            ("package/sym", None, {"type": tarfile.SYMTYPE, "linkname": "/etc/passwd"}),
            ("package/hard", None, {"type": tarfile.LNKTYPE, "linkname": "package/real.js"}),
            ("package/fifo", None, {"type": tarfile.FIFOTYPE}),
            ("package/dev", None, {"type": tarfile.CHRTYPE}),
        ]
    )
    out = unpacked(tmp_path, data)
    assert sorted(p.name for p in out.iterdir()) == ["real.js"]


@pytest.mark.parametrize(
    "name",
    ["package/../../evil", "../evil", "/etc/evil", "package/a/../../../evil", "package\\..\\evil"],
)
def test_unpack_refuses_a_path_that_climbs_or_is_absolute(tmp_path: Path, name: str) -> None:
    data = archive([(name, b"x", {})])
    with pytest.raises(deps_node_run.RefusalError, match=r"x@1\.0\.0"):
        unpacked(tmp_path, data)
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path.parent / "evil").exists()


def test_unpack_refuses_names_that_differ_only_by_case(tmp_path: Path) -> None:
    data = package_tar({"Readme.md": b"1", "README.md": b"2"})
    with pytest.raises(deps_node_run.RefusalError, match="differ only by case"):
        unpacked(tmp_path, data)


def test_unpack_refuses_a_file_that_is_also_a_directory(tmp_path: Path) -> None:
    data = archive([("package/a", b"1", {}), ("package/a/b", b"2", {})])
    with pytest.raises(deps_node_run.RefusalError, match="below a file"):
        unpacked(tmp_path, data)


def test_unpack_refuses_a_file_written_twice(tmp_path: Path) -> None:
    data = archive([("package/a", b"1", {}), ("package/a", b"2", {})])
    with pytest.raises(deps_node_run.RefusalError, match="cannot be unpacked"):
        unpacked(tmp_path, data)


def test_unpack_stops_at_the_size_and_count_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_node_run, "MAX_UNPACKED_BYTES", 10)
    with pytest.raises(deps_node_run.RefusalError, match="unpacks to more than"):
        unpacked(tmp_path, package_tar({"a": b"x" * 11}))
    monkeypatch.setattr(deps_node_run, "MAX_MEMBERS", 2)
    with pytest.raises(deps_node_run.RefusalError, match="more than 2 files"):
        unpacked(tmp_path / "two", package_tar({"a": b"1", "b": b"1", "c": b"1"}))


def test_unpack_refuses_a_file_that_is_not_a_gzipped_tar(tmp_path: Path) -> None:
    with pytest.raises(deps_node_run.RefusalError, match="cannot be unpacked"):
        unpacked(tmp_path, b"not a tarball at all")


class Registry:
    """A local HTTP server for tarballs, with the faults a registry can have."""

    def __init__(self, tarballs: dict[str, bytes]) -> None:
        self.tarballs = tarballs
        self.requests: list[str] = []
        self.fail: dict[str, int] = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append(self.path)
                code = outer.fail.get(self.path)
                if code in (301, 302):
                    self.send_response(code)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.end_headers()
                elif code:
                    self.send_response(code)
                    self.end_headers()
                elif self.path in outer.tarballs:
                    body = outer.tarballs[self.path]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def registry() -> Iterator[Registry]:
    found = Registry({})
    yield found
    found.server.shutdown()
    found.server.server_close()


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    inbox, tarballs, mount = tmp_path / "in", tmp_path / "tarballs", tmp_path / "mount"
    for folder in (inbox, tarballs, mount):
        folder.mkdir()
    monkeypatch.setattr(deps_node_run, "LIST", str(inbox / "list.jsonl"))
    monkeypatch.setattr(deps_node_run, "TARBALLS", str(tarballs))
    monkeypatch.setattr(deps_node_run, "TREE", "/work")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    return inbox, tarballs, mount


def run_list(
    sandbox: tuple[Path, Path, Path], registry: Registry, packages: dict[str, Any], root: Any
) -> str:
    """The list the controller would write, with the registry's host swapped for the local one."""
    text = parse(lock(packages, root)).text.replace(REGISTRY, registry.url)
    sandbox[0].joinpath("list.jsonl").write_text(text)
    return text


def test_a_lock_is_fetched_and_installed_the_way_npm_lays_it_out(
    sandbox: tuple[Path, Path, Path], registry: Registry
) -> None:
    left = package_tar({"package.json": b'{"name":"left-pad"}', "index.js": b"1"})
    tool = package_tar({"package.json": b"{}", "bin/tool.js": b"#!/usr/bin/env node"})
    nested = package_tar({"package.json": b'{"name":"left-pad"}', "index.js": b"2"})
    registry.tarballs = {
        "/left-pad/-/left-pad-1.0.0.tgz": left,
        "/@s/tool/-/tool-2.0.0.tgz": tool,
        "/left-pad/-/left-pad-0.5.0.tgz": nested,
    }
    packages = {
        "node_modules/left-pad": locked("left-pad", "1.0.0", left),
        "node_modules/@s/tool": locked("@s/tool", "2.0.0", tool, bin={"tool": "bin/tool.js"}),
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "packages/a": {"version": "1.0.0"},
        "packages/a/node_modules/left-pad": locked("left-pad", "0.5.0", nested),
        "node_modules/wasm": {
            **locked("wasm", "1.0.0", b"never fetched"),
            "cpu": ["wasm32"],
        },
        "node_modules/windows": {
            **locked("windows", "1.0.0", b"never fetched"),
            "os": ["win32"],
        },
    }
    run_list(sandbox, registry, packages, {})
    assert deps_node_run.fetch() == 0
    assert sorted(registry.requests) == sorted(
        [
            "/left-pad/-/left-pad-1.0.0.tgz",
            "/@s/tool/-/tool-2.0.0.tgz",
            "/left-pad/-/left-pad-0.5.0.tgz",
        ]
    )
    mount = sandbox[2]
    assert deps_node_run.install(mount) == 0
    assert (mount / "node_modules/left-pad/index.js").read_bytes() == b"1"
    assert (mount / "packages/a/node_modules/left-pad/index.js").read_bytes() == b"2"
    link = mount / "node_modules/.bin/tool"
    assert os.readlink(link) == "../@s/tool/bin/tool.js"
    assert os.access(link, os.X_OK)
    assert os.readlink(mount / "node_modules/a") == "/work/packages/a"
    assert not (mount / "node_modules/wasm").exists()
    assert not (mount / "node_modules/windows").exists()


def test_a_body_that_does_not_match_the_lock_is_not_kept_and_is_named(
    sandbox: tuple[Path, Path, Path], registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    good = package_tar({"index.js": b"1"})
    registry.tarballs = {"/left-pad/-/left-pad-1.0.0.tgz": package_tar({"index.js": b"evil"})}
    run_list(sandbox, registry, {"node_modules/left-pad": locked("left-pad", "1.0.0", good)}, {})
    assert deps_node_run.fetch() == deps_node_run.REFUSED
    assert (
        "refused the download does not match the hash in the lock: left-pad@1.0.0"
        in capsys.readouterr().err
    )
    assert list(sandbox[1].iterdir()) == []


def test_an_install_refuses_a_tarball_that_changed_after_the_fetch(
    sandbox: tuple[Path, Path, Path], registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    data = package_tar({"index.js": b"1"})
    registry.tarballs = {"/left-pad/-/left-pad-1.0.0.tgz": data}
    packages = {"node_modules/left-pad": locked("left-pad", "1.0.0", data)}
    run_list(sandbox, registry, packages, {})
    assert deps_node_run.fetch() == 0
    (sandbox[1] / next(iter(os.listdir(sandbox[1])))).write_bytes(package_tar({"index.js": b"2"}))
    assert deps_node_run.install(sandbox[2]) == 1
    assert "left-pad@1.0.0" in capsys.readouterr().err
    assert not (sandbox[2] / "node_modules").exists()


def test_an_install_names_the_package_whose_archive_climbs_out(
    sandbox: tuple[Path, Path, Path], registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = archive([("package/../../../escaped", b"x", {})])
    registry.tarballs = {"/left-pad/-/left-pad-1.0.0.tgz": evil}
    packages = {"node_modules/left-pad": locked("left-pad", "1.0.0", evil)}
    run_list(sandbox, registry, packages, {})
    assert deps_node_run.fetch() == 0
    assert deps_node_run.install(sandbox[2]) == 1
    assert "left-pad@1.0.0" in capsys.readouterr().err
    assert not list(sandbox[2].parent.glob("**/escaped"))


@pytest.mark.parametrize(
    ("code", "status", "words"),
    [
        (404, 3, "refused left-pad@1.0.0 is not on the registry"),
        (302, 3, "refused the registry answered 302 for left-pad@1.0.0"),
        (503, 4, "the registry answered 503 for left-pad@1.0.0"),
    ],
)
def test_a_registry_that_errors_or_redirects_fails_the_fetch_with_the_package_named(
    sandbox: tuple[Path, Path, Path],
    registry: Registry,
    capsys: pytest.CaptureFixture[str],
    code: int,
    status: int,
    words: str,
) -> None:
    data = package_tar({"index.js": b"1"})
    run_list(sandbox, registry, {"node_modules/left-pad": locked("left-pad", "1.0.0", data)}, {})
    registry.tarballs = {}
    registry.fail = {"/left-pad/-/left-pad-1.0.0.tgz": code}
    assert deps_node_run.fetch() == status
    assert words in capsys.readouterr().err
    if code == 503:
        assert len(registry.requests) == deps_node_run.ATTEMPTS
    else:
        assert len(registry.requests) == 1


def test_a_tarball_over_the_size_limit_is_refused_while_it_downloads(
    sandbox: tuple[Path, Path, Path],
    registry: Registry,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = package_tar({"index.js": os.urandom(3 << 20)})
    registry.tarballs = {"/left-pad/-/left-pad-1.0.0.tgz": data}
    run_list(sandbox, registry, {"node_modules/left-pad": locked("left-pad", "1.0.0", data)}, {})
    monkeypatch.setattr(deps_node_run, "MAX_TARBALL_BYTES", 2 << 20)
    assert deps_node_run.fetch() == deps_node_run.REFUSED
    assert "refused left-pad@1.0.0 is over 2 MiB" in capsys.readouterr().err
    assert list(sandbox[1].iterdir()) == []


def test_the_containers_are_given_the_list_and_the_program_and_nothing_from_the_repo() -> None:
    npmrc = b"registry=https://evil.test\nscript-shell=/tmp/x\n//evil.test/:_authToken=t"
    chosen = choose(files(GOOD, GOOD_ROOT, extra={".npmrc": npmrc}))
    assert chosen is not None
    resolved = NODE.resolve(chosen, chosen.text or "")
    for step in (NODE.fetch(resolved), NODE.install(resolved)):
        assert sorted(step.files) == ["list.jsonl", "run.py"]
        assert b"evil.test" not in step.files["list.jsonl"]
        assert step.argv[:3] == ("python", "-I", "/relay/in/run.py")
        assert not step.env
    assert NODE.hosts == ("registry.npmjs.org",)


WORKSPACE = {
    "node_modules/a": {"resolved": "packages/a", "link": True},
    "packages/a": {"version": "1.0.0"},
}


def test_a_link_to_a_folder_with_no_package_json_in_the_commit_is_refused() -> None:
    with pytest.raises(DependencyError, match=r"a links to packages/a, which has no package\.json"):
        choose(files(WORKSPACE))


def test_more_names_the_manifest_of_each_linked_folder() -> None:
    found = files(WORKSPACE)
    assert deps_node.more(found, lambda: ()) == ("packages/a/package.json",)
    assert deps_node.more({"package.json": b"{}"}, lambda: ()) == ()
    assert deps_node.more({"package-lock.json": b"{nope"}, lambda: ()) == ()


def fetched(tmp_path: Path, tarballs: dict[str, bytes]) -> tuple[Any, Path]:
    packages = {
        f"node_modules/{name}": locked(name, "1.0.0", data) for name, data in tarballs.items()
    }
    resolved = parse(lock(packages))
    folder = tmp_path / "fetched"
    folder.mkdir()
    for line in resolved.text.splitlines():
        entry = json.loads(line)
        (folder / deps_node_run.file_name(entry)).write_bytes(tarballs[entry["name"]])
    return resolved, folder


def test_verify_counts_the_tarballs_that_match_the_lock(tmp_path: Path) -> None:
    resolved, folder = fetched(
        tmp_path, {"a": package_tar({"i": b"1"}), "b": package_tar({"i": b"2"})}
    )
    assert deps_node.verify(resolved, folder) == 2


@pytest.mark.parametrize("fault", ["changed", "extra", "folder", "link", "nested", "part"])
def test_verify_refuses_a_download_that_holds_more_or_less_than_the_lock_says(
    tmp_path: Path, fault: str
) -> None:
    resolved, folder = fetched(tmp_path, {"a": package_tar({"i": b"1"})})
    first = next(folder.iterdir())
    if fault == "changed":
        first.write_bytes(package_tar({"i": b"evil"}))
    elif fault == "extra":
        (folder / "other.tgz").write_bytes(b"x")
    elif fault == "folder":
        (folder / "dir").mkdir()
    elif fault == "link":
        (folder / "link.tgz").symlink_to(first)
    elif fault == "nested":
        (folder / "dir").mkdir()
        (folder / "dir" / first.name).write_bytes(first.read_bytes())
    else:
        (folder / (first.name + ".part")).write_bytes(b"x")
    with pytest.raises(DependencyError):
        deps_node.verify(resolved, folder)


def test_a_failed_install_says_what_the_program_said_and_a_failed_fetch_names_a_refused_host(
    tmp_path: Path,
) -> None:
    with pytest.raises(DependencyError, match=r"^left-pad@1\.0\.0: the archive path"):
        deps_node.install_failed("noise\nrelay-install: left-pad@1.0.0: the archive path 'x'\n")
    with pytest.raises(DependencyError, match="the install failed: boom"):
        deps_node.install_failed("boom")
    context = FetchContext(["evil.test:443"], "linux/aarch64", ("registry.npmjs.org",), {}, str)
    with pytest.raises(DependencyError, match=r"evil\.test:443 is not one of registry\.npmjs\.org"):
        deps_node.fetch_failed("", context)


def test_oversize_names_the_largest_tarballs(tmp_path: Path) -> None:
    _, folder = fetched(tmp_path, {"a": b"x" * 3000, "b": b"x" * 1000})
    assert deps_node.oversize(folder, 4000).startswith("0 MB; the largest are a@1.0.0 (0 MB)")


def test_the_ecosystem_replaces_the_environments_setup_and_keeps_its_variables() -> None:
    assert NODE.setup == ("sh", "-c", deps_node.SETUP)
    assert NODE.variables == {}
    assert NODE.path_dirs == ()
    assert NODE.note.format(count=3).startswith("node_modules holds the 3 packages")


def unpacked_with(tmp_path: Path, data: bytes, bundled: tuple[str, ...] = ()) -> Path:
    tmp_path.mkdir(exist_ok=True)
    tarball = tmp_path / "x.tgz"
    tarball.write_bytes(data)
    target = tmp_path / "out"
    deps_node_run.unpack(tarball, target, "x@1.0.0", bundled)
    return target


def test_a_member_under_node_modules_is_refused_unless_the_lock_bundles_that_path(
    tmp_path: Path,
) -> None:
    data = package_tar({"index.js": b"1", "node_modules/inner/index.js": b"2"})
    with pytest.raises(deps_node_run.RefusalError, match=r"x@1\.0\.0 holds node_modules/inner"):
        unpacked_with(tmp_path / "none", data)
    with pytest.raises(deps_node_run.RefusalError, match=r"holds node_modules/inner/index\.js"):
        unpacked_with(tmp_path / "other", data, ("node_modules/else",))
    out = unpacked_with(tmp_path / "ok", data, ("node_modules/inner",))
    assert (out / "node_modules/inner/index.js").read_bytes() == b"2"


def test_a_folder_on_the_way_to_a_bundled_path_is_allowed_and_a_file_there_is_not(
    tmp_path: Path,
) -> None:
    folders = archive(
        [
            ("package/node_modules", None, {}),
            ("package/node_modules/inner", None, {}),
            ("package/node_modules/inner/i.js", b"1", {}),
        ]
    )
    assert unpacked_with(tmp_path / "a", folders, ("node_modules/inner",)).is_dir()
    sneaky = archive([("package/node_modules", b"file", {})])
    with pytest.raises(deps_node_run.RefusalError, match="holds node_modules"):
        unpacked_with(tmp_path / "b", sneaky, ("node_modules/inner",))


def test_a_package_cannot_write_into_the_path_of_another_locked_package(
    sandbox: tuple[Path, Path, Path], registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    sneaky = package_tar({"index.js": b"1", "node_modules/b/index.js": b"evil"})
    plain = package_tar({"index.js": b"2"})
    registry.tarballs = {"/a/-/a-1.0.0.tgz": sneaky, "/b/-/b-1.0.0.tgz": plain}
    packages = {
        "node_modules/a": locked("a", "1.0.0", sneaky),
        "node_modules/a/node_modules/b": locked("b", "1.0.0", plain),
    }
    run_list(sandbox, registry, packages, {})
    assert deps_node_run.fetch() == 0
    assert deps_node_run.install(sandbox[2]) == 1
    assert "a@1.0.0 holds node_modules/b/index.js" in capsys.readouterr().err
    assert (
        not (sandbox[2] / "node_modules/a/node_modules/b/index.js").exists()
        or (sandbox[2] / "node_modules/a/node_modules/b/index.js").read_bytes() != b"evil"
    )


def test_a_bundled_path_in_the_lock_lets_the_package_carry_it(
    sandbox: tuple[Path, Path, Path], registry: Registry
) -> None:
    outer = package_tar({"index.js": b"1", "node_modules/inner/index.js": b"inner"})
    registry.tarballs = {"/outer/-/outer-1.0.0.tgz": outer}
    packages = {
        "node_modules/outer": locked("outer", "1.0.0", outer),
        "node_modules/outer/node_modules/inner": {"version": "1.0.0", "inBundle": True},
    }
    run_list(sandbox, registry, packages, {})
    assert deps_node_run.fetch() == 0
    assert deps_node_run.install(sandbox[2]) == 0
    assert (sandbox[2] / "node_modules/outer/node_modules/inner/index.js").read_bytes() == b"inner"
    assert not (sandbox[2] / "node_modules/outer/node_modules/.bin").exists()


@pytest.mark.parametrize("name", ["package/" + "a/" * 129 + "f", "package/" + "x" * 4097])
def test_a_member_path_over_the_limits_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(deps_node_run.RefusalError, match="a path over 4096 bytes or 128 parts"):
        unpacked_with(tmp_path, archive([(name, b"1", {})]))


def test_a_deep_path_inside_the_limits_unpacks_fast(tmp_path: Path) -> None:
    name = "package/" + "/".join(["d"] * 100) + "/f"
    out = unpacked_with(tmp_path, archive([(name, b"1", {})]))
    assert (out / "/".join(["d"] * 100) / "f").read_bytes() == b"1"


class Closing:
    """A server that promises a body and closes after part of it, with or without chunks."""

    def __init__(self, chunked: bool) -> None:
        self.requests = 0
        self.chunked = chunked
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(8)
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                client, _ = self.socket.accept()
            except OSError:
                return
            self.requests += 1
            client.recv(65536)
            if self.chunked:
                head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                client.sendall(head + b"64\r\n" + b"x" * 100 + b"\r\n")
            else:
                client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n" + b"x" * 100)
            client.close()


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_a_body_that_ends_early_is_an_outage_that_is_retried_not_a_wrong_hash(
    sandbox: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], chunked: bool
) -> None:
    server = Closing(chunked)
    data = package_tar({"index.js": b"1"})
    text = parse(lock({"node_modules/left-pad": locked("left-pad", "1.0.0", data)})).text
    sandbox[0].joinpath("list.jsonl").write_text(text.replace(REGISTRY, server.url))
    assert deps_node_run.fetch() == deps_node_run.OUTAGE
    said = capsys.readouterr().err
    assert said.startswith("relay-fetch: left-pad@1.0.0")
    assert "refused" not in said
    assert server.requests == deps_node_run.ATTEMPTS
    assert list(sandbox[1].iterdir()) == []
    server.socket.close()


def test_a_workspace_package_and_a_folder_dependency_get_their_commands_linked_through_the_link(
    sandbox: tuple[Path, Path, Path], registry: Registry
) -> None:
    packages = {
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "packages/a": {"version": "1.0.0", "bin": {"hello": "bin/hello.js"}},
        "node_modules/loc": {"resolved": "vendor/loc", "link": True},
        "vendor/loc": {"name": "loc", "version": "1.0.0", "bin": {"locate": "run.js"}},
    }
    text = parse(lock(packages)).text
    sandbox[0].joinpath("list.jsonl").write_text(text)
    assert deps_node_run.install(sandbox[2]) == 0
    mount = sandbox[2]
    assert os.readlink(mount / "node_modules/.bin/hello") == "../a/bin/hello.js"
    assert os.readlink(mount / "node_modules/.bin/locate") == "../loc/run.js"
    assert os.readlink(mount / "node_modules/a") == "/work/packages/a"


@pytest.mark.parametrize(
    "folder", ["_private/pkg", ".hidden/pkg", "my packages/pkg", "a b/c d", "..x/y", "%41/pkg"]
)
def test_repo_folders_that_start_with_a_dot_or_underscore_or_hold_spaces_are_accepted(
    folder: str,
) -> None:
    packages = {
        "node_modules/p": {"resolved": folder, "link": True},
        folder: {"version": "1.0.0", "dependencies": {"left-pad": "1.0.0"}},
        f"{folder}/node_modules/left-pad": package("left-pad"),
    }
    found = entries(lock(packages))
    assert [e["path"] for e in found] == sorted(
        ["node_modules/p", f"{folder}/node_modules/left-pad"]
    )


@pytest.mark.parametrize(
    "folder", [".", "..", ".git", "a/.git/b", "a/../b", "a//b", "x/node_modules", "a\\b", "a\nb"]
)
def test_repo_folders_that_climb_or_are_git_or_node_modules_are_refused(folder: str) -> None:
    packages = {
        "node_modules/p": {"resolved": folder, "link": True},
        folder: {"version": "1.0.0"},
    }
    with pytest.raises(DependencyError):
        parse(lock(packages))


def test_a_scoped_package_may_be_named_with_an_encoded_slash_in_its_url() -> None:
    entry = package("@s/pkg")
    entry["resolved"] = f"{REGISTRY}/@s%2fpkg/-/pkg-1.0.0.tgz"
    found = entries(lock({"node_modules/@s/pkg": entry}))
    assert found[0]["name"] == "@s/pkg"
    entry["resolved"] = f"{REGISTRY}/@s%2Fother/-/pkg-1.0.0.tgz"
    with pytest.raises(DependencyError, match="not @s/pkg"):
        parse(lock({"node_modules/@s/pkg": entry}))


@pytest.mark.parametrize(
    ("answer", "outage"),
    [
        ("Tunnel connection failed: 502 Bad Gateway", True),
        ("Tunnel connection failed: 503 Service Unavailable", True),
        ("Tunnel connection failed: 403 Forbidden", False),
    ],
)
def test_a_proxy_that_cannot_reach_the_registry_is_an_outage_and_one_that_refuses_is_not(
    answer: str, outage: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.error
    import urllib.request

    class Opener:
        def open(self, request: Any, timeout: float) -> Any:
            raise urllib.error.URLError(OSError(answer))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())
    entry = {
        "name": "left-pad",
        "version": "1.0.0",
        "url": "https://registry.npmjs.org/left-pad/-/left-pad-1.0.0.tgz",
        "integrity": integrity(b"x"),
    }
    expected = OSError if outage else deps_node_run.RefusalError
    with pytest.raises(expected) as caught:
        deps_node_run.download(entry, tmp_path / "x.tgz")
    assert isinstance(caught.value, deps_node_run.RefusalError) is not outage
