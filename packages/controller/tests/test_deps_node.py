"""The npm lock rules, and the two programs that fetch and unpack what the lock lists, run
against a real HTTP server and real tarballs."""

import base64
import hashlib
import http.server
import io
import json
import os
import tarfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from relay_controller import deps_node, deps_node_run
from relay_controller.deps_node import NODE, entries, parse
from relay_controller.deps_types import DependencyError, FetchContext

REGISTRY = "https://registry.npmjs.org"


def choose(found: Any, cached: tuple[str, ...] = ()) -> Any:
    return deps_node.choose(found, lambda path: path in cached)


def integrity(data: bytes = b"x", algorithm: str = "sha512") -> str:
    digest = hashlib.new(algorithm, data).digest()
    return f"{algorithm}-{base64.b64encode(digest).decode()}"


def package(name: str, version: str = "1.0.0", **more: Any) -> dict[str, Any]:
    bare = name.rsplit("/", 1)[-1]
    return {
        "version": version,
        "resolved": f"{REGISTRY}/{name}/-/{bare}-{version}.tgz",
        "integrity": integrity(name.encode()),
        **more,
    }


def lock(packages: dict[str, Any], root: dict[str, Any] | None = None, version: int = 3) -> bytes:
    body = {"name": "app", "lockfileVersion": version, "packages": {"": root or {}, **packages}}
    return json.dumps(body).encode()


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
def test_another_package_manager_is_refused_only_when_there_is_no_npm_lock_and_there_are_deps(
    other: str,
) -> None:
    manifest = json.dumps({"dependencies": {"a": "1"}}).encode()
    with pytest.raises(DependencyError, match=f"{other} is committed.*package-lock.json"):
        choose({"package.json": manifest, other: b"x"})
    bare = json.dumps({"name": "app"}).encode()
    assert choose({"package.json": bare, other: b"x"}) is None
    with_lock = files(GOOD, GOOD_ROOT, extra={other: b"x"})
    assert choose(with_lock) is not None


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
    assert [e["path"] for e in found] == ["node_modules/a"]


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


def test_the_setup_script_links_every_node_modules_folder_of_the_mount(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    tree = tmp_path / "work"
    for where in ("node_modules/left-pad", "node_modules/@s/p", "packages/a/node_modules/x"):
        (mount / where).mkdir(parents=True)
    (mount / "node_modules/.bin").mkdir()
    tree.mkdir()
    script = deps_node.SETUP.replace(deps_node.MOUNT, str(mount)).replace("/work", str(tree))
    assert os.system(script) == 0
    assert (tree / "node_modules/left-pad").resolve() == (mount / "node_modules/left-pad").resolve()
    assert (tree / "node_modules/@s").is_symlink()
    assert (tree / "node_modules/.bin").is_symlink()
    assert (tree / "packages/a/node_modules/x").is_symlink()
    assert not (tree / "node_modules").is_symlink()
    assert os.system(script) == 0


def archive(members: list[tuple[str, bytes | None, dict[str, Any]]]) -> bytes:
    """A gzipped tar: (name, content or None for a directory, extra TarInfo fields)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, content, extra in members:
            info = tarfile.TarInfo(name)
            info.mode = extra.pop("mode", 0o644)
            for key, value in extra.items():
                setattr(info, key, value)
            if content is None and "type" not in extra:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif content is None:
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return out.getvalue()


def package_tar(files_: dict[str, bytes], **modes: int) -> bytes:
    return archive([(f"package/{n}", c, {"mode": modes.get(n, 0o644)}) for n, c in files_.items()])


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


def locked(path: str, name: str, version: str, data: bytes, **more: Any) -> dict[str, Any]:
    bare = name.rsplit("/", 1)[-1]
    entry = package(name, version, **more)
    entry["resolved"] = f"{REGISTRY}/{name}/-/{bare}-{version}.tgz"
    entry["integrity"] = integrity(data)
    return entry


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
        "node_modules/left-pad": locked("", "left-pad", "1.0.0", left),
        "node_modules/@s/tool": locked("", "@s/tool", "2.0.0", tool, bin={"tool": "bin/tool.js"}),
        "node_modules/a": {"resolved": "packages/a", "link": True},
        "packages/a": {"version": "1.0.0"},
        "packages/a/node_modules/left-pad": locked("", "left-pad", "0.5.0", nested),
        "node_modules/wasm": {
            **locked("", "wasm", "1.0.0", b"never fetched"),
            "cpu": ["wasm32"],
        },
        "node_modules/windows": {
            **locked("", "windows", "1.0.0", b"never fetched"),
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
    run_list(
        sandbox, registry, {"node_modules/left-pad": locked("", "left-pad", "1.0.0", good)}, {}
    )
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
    packages = {"node_modules/left-pad": locked("", "left-pad", "1.0.0", data)}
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
    packages = {"node_modules/left-pad": locked("", "left-pad", "1.0.0", evil)}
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
    run_list(
        sandbox, registry, {"node_modules/left-pad": locked("", "left-pad", "1.0.0", data)}, {}
    )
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
    run_list(
        sandbox, registry, {"node_modules/left-pad": locked("", "left-pad", "1.0.0", data)}, {}
    )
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
        f"node_modules/{name}": locked("", name, "1.0.0", data) for name, data in tarballs.items()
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
    assert NODE.path_dirs == ("node_modules/.bin",)
    assert NODE.note.format(count=3).startswith("node_modules holds the 3 packages")
