"""The Chromium builds a locked Playwright runs, fetched beside its packages.

The revisions come from the `browsers.json` of the locked `playwright-core`, and the archives from
the hosts Playwright itself uses for them. The first download of a build is trusted and its sha256
kept in a record under the cache root that pruning never touches; a later download of the same
build with another hash is refused.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import uuid
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
)

HOSTS = ("cdn.playwright.dev", "storage.googleapis.com")
MOUNT = "/opt/relay-browsers"
MIN_VERSION = (1, 63, 0)
RECORD = "browser-hashes.json"
DOWNLOADS = "browser-downloads"
SCRIPT = Path(__file__).with_name("deps_browsers_run.py")
BROWSERS = ("chromium", "chromium-headless-shell")
FOLDERS = {"x86_64": "linux64", "aarch64": "linux-arm64"}
ARCHIVE_NAMES = {
    "chromium": {"x86_64": "chrome-linux64", "aarch64": "chrome-linux-arm64"},
    "chromium-headless-shell": {
        "x86_64": "chrome-headless-shell-linux64",
        "aarch64": "chrome-headless-shell-linux-arm64",
    },
}
PROGRAMS = {"chromium": "chrome", "chromium-headless-shell": "chrome-headless-shell"}
REVISION = re.compile(r"[0-9]{1,8}")
BROWSER_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2,3}")
FILE = re.compile(r"(chromium|chromium_headless_shell)-([0-9]+)\.zip")
PLATFORM = re.compile(r"linux/(x86_64|aarch64)")


def _version(text: str) -> tuple[int, ...] | None:
    found = re.match(r"([0-9]+)\.([0-9]+)\.([0-9]+)", text)
    return tuple(int(part) for part in found.groups()) if found else None


def _directory(name: str, revision: str) -> str:
    return f"{name.replace('-', '_')}-{revision}"


def read_json(raw: bytes, name: str) -> dict[str, Any]:
    try:
        found = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise DependencyError(f"playwright-core's {name} cannot be read: {error}") from error
    if not isinstance(found, dict):
        raise DependencyError(f"playwright-core's {name} is not a JSON object")
    return found


def entries(browsers: bytes, package: bytes, platform: str) -> list[dict[str, Any]]:
    """The downloads for `platform` (`linux/aarch64`) of the locked playwright-core whose
    `browsers.json` and `package.json` are given, one entry per Chromium build it runs."""
    where = PLATFORM.fullmatch(platform)
    if where is None:
        raise DependencyError(
            f"browsers are fetched for linux/x86_64 and linux/aarch64, not {platform}"
        )
    arch = where[1]
    version = _version(str(read_json(package, "package.json").get("version", "")))
    if version is None or version < MIN_VERSION:
        raise DependencyError(
            "playwright-core "
            f"{read_json(package, 'package.json').get('version', 'of an unknown version')} is "
            f"older than {'.'.join(map(str, MIN_VERSION))}, the first relay fetches Chromium for; "
            "update @playwright/test and commit the lock"
        )
    listed = read_json(browsers, "browsers.json").get("browsers")
    if not isinstance(listed, list):
        raise DependencyError("playwright-core's browsers.json lists no browsers")
    found: list[dict[str, Any]] = []
    for item in listed:
        if not isinstance(item, dict) or item.get("name") not in BROWSERS:
            continue
        name = item["name"]
        revision, build = item.get("revision"), item.get("browserVersion")
        if not (
            isinstance(revision, str)
            and REVISION.fullmatch(revision)
            and isinstance(build, str)
            and BROWSER_VERSION.fullmatch(build)
        ):
            raise DependencyError(f"browsers.json has {name} with no usable revision or version")
        overrides = item.get("revisionOverrides") or {}
        if any(str(key).startswith(("debian", "ubuntu", "linux")) for key in overrides):
            raise DependencyError(f"browsers.json overrides the {name} revision on Linux")
        folder, archive = FOLDERS[arch], ARCHIVE_NAMES[name][arch]
        found.append(
            {
                "name": name,
                "revision": revision,
                "version": build,
                "arch": arch,
                "dir": _directory(name, revision),
                "url": f"https://{HOSTS[0]}/builds/cft/{build}/{folder}/{archive}.zip",
                "hosts": list(HOSTS),
                "executable": f"{archive}/{PROGRAMS[name]}",
            }
        )
    return sorted(found, key=lambda e: e["name"])


def render(found: list[dict[str, Any]]) -> Resolved:
    body = "".join(json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n" for e in found)
    names = frozenset(f"{e['name']}-{e['revision']}" for e in found)
    return Resolved(body, names, hashlib.sha256(body.encode()).hexdigest())


URL = re.compile(
    rf"https://{re.escape(HOSTS[0])}/builds/cft/{BROWSER_VERSION.pattern}/(?:linux64|linux-arm64)/"
    r"chrome(?:-headless-shell)?-linux(?:64|-arm64)\.zip"
)


def chosen_for(browsers: bytes, package: bytes, platform: str) -> tuple[Chosen, dict[str, bytes]]:
    """The browsers the locked playwright-core names for `platform`, as a list to fetch, with the
    file that decides it for the cache key."""
    found = render(entries(browsers, package, platform))
    return Chosen("playwright", text=found.text), {"browsers.json": browsers}


def playwright_inputs(
    chosen: Chosen, tree: Path, platform: str
) -> tuple[Chosen, Mapping[str, bytes]] | None:
    """The browsers of the playwright-core a node install holds, read from its tree, or None when
    the lock has none. The package nearest the root is the one whose browsers are fetched."""
    paths = sorted(
        (
            json.loads(line)["path"]
            for line in (chosen.text or "").splitlines()
            if json.loads(line).get("name") == "playwright-core" and "url" in json.loads(line)
        ),
        key=lambda path: (path.count("/"), path),
    )
    if not paths:
        return None
    base = tree / paths[0]
    try:
        raw = {name: (base / name) for name in ("browsers.json", "package.json")}
        if any(path.is_symlink() or not path.is_file() for path in raw.values()):
            raise DependencyError(f"{paths[0]} has no browsers.json and package.json")
        return chosen_for(
            raw["browsers.json"].read_bytes(), raw["package.json"].read_bytes(), platform
        )
    except OSError as error:
        raise DependencyError(f"{paths[0]} cannot be read for its browsers: {error}") from error


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The list as the containers will read it, checked again line by line."""
    if chosen.text is None or chosen.text != text:
        raise DependencyError("the browser list is missing or does not match")
    found: list[dict[str, Any]] = []
    for line in text.splitlines():
        entry = json.loads(line)
        if (
            entry.get("name") not in BROWSERS
            or not URL.fullmatch(str(entry.get("url")))
            or entry.get("hosts") != list(HOSTS)
            or entry.get("dir") != _directory(entry["name"], str(entry.get("revision")))
        ):
            raise DependencyError("the browser list names a download relay does not make")
        found.append(entry)
    return render(found)


def fetch(resolved: Resolved) -> Step:
    return Step(
        ("python", "-I", "/relay/in/run.py", "fetch"),
        {"run.py": SCRIPT.read_bytes(), "list.jsonl": resolved.text.encode()},
    )


def install(resolved: Resolved) -> Step:
    return Step(
        ("python", "-I", "/relay/in/run.py", "install", MOUNT),
        {"run.py": SCRIPT.read_bytes(), "list.jsonl": resolved.text.encode()},
    )


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            hasher.update(chunk)
    return hasher.hexdigest()


@contextlib.contextmanager
def _locked(record: Path):  # type: ignore[no-untyped-def]
    record.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(record.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def trust(record: Path, build: str, digest: str, write: bool = True) -> None:
    """Keep `digest` as the hash of `build` when it is the first download of it. A later one with
    another hash raises DependencyError. With `write` false nothing is kept."""
    with _locked(record):
        try:
            held = json.loads(record.read_text("utf-8"))
        except FileNotFoundError:
            held = {}
        except (OSError, ValueError, RecursionError) as error:
            raise DependencyError(
                f"the record of browser hashes cannot be read: {error}"
            ) from error
        if not isinstance(held, dict):
            raise DependencyError("the record of browser hashes is not a JSON object")
        was = held.get(build)
        if was is None:
            if not write:
                return
            held[build] = digest
            scratch = record.with_suffix(f".{uuid.uuid4().hex[:6]}")
            scratch.write_text(json.dumps(held, sort_keys=True, indent=1), encoding="utf-8")
            os.replace(scratch, record)
        elif was != digest:
            raise DependencyError(
                f"the download of {build} has sha256 {digest}, but its first download had "
                f"{was}; the build is refused as a changed dependency"
            )


def _checked(path: Path, entry: dict[str, Any], record: Path) -> str:
    """The sha256 of the archive at `path` once it opens as a zip whose members all read, and is
    not another hash than the one kept for its build. Nothing is written."""
    try:
        with zipfile.ZipFile(path) as bundle:
            bad = bundle.testzip()
    except (zipfile.BadZipFile, OSError, EOFError) as error:
        raise DependencyError(
            f"the download of {entry['name']} is not a whole zip: {error}"
        ) from error
    if bad is not None:
        raise DependencyError(f"the download of {entry['name']} has a damaged member: {bad}")
    digest = _digest(path)
    trust(record, _build(entry), digest, write=False)
    return digest


def _build(entry: dict[str, Any]) -> str:
    return f"{entry['name']}-{entry['revision']}-{entry['version']}-{entry['arch']}"


def _archives(resolved: Resolved, fetched: Path) -> list[tuple[Path, dict[str, Any]]]:
    listed = {e["dir"]: e for e in map(json.loads, resolved.text.splitlines())}
    found: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(fetched.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} is not a plain file")
        if path.is_dir():
            raise DependencyError(f"{path.relative_to(fetched)} is a folder in the download")
        entry = listed.get(path.name.removesuffix(".zip")) if path.parent == fetched else None
        if entry is None or not FILE.fullmatch(path.name):
            raise DependencyError(f"{path.relative_to(fetched)} is not a browser the lock names")
        found.append((path, entry))
    if len(found) != len(listed):
        raise DependencyError(
            f"{len(listed) - len(found)} of the listed browsers were not downloaded"
        )
    return found


def verify_in(record: Path, resolved: Resolved, fetched: Path) -> int:
    """Check every file of `fetched`: one whole zip per listed browser and nothing else, none
    with another hash than the record keeps for its build. Nothing is recorded yet. Return how
    many came."""
    found = _archives(resolved, fetched)
    for path, entry in found:
        _checked(path, entry, record)
    return len(found)


def _kept_path(downloads: Path, entry: dict[str, Any]) -> Path:
    return downloads / f"{_build(entry)}.zip"


def accept_in(record: Path, downloads: Path, resolved: Resolved, fetched: Path) -> None:
    """Keep the hash of each archive as the first one of its build, once its install worked, and
    the archive itself in `downloads` in place of an older one of the same browser and
    architecture, so the next build of it downloads nothing."""
    for path, entry in _archives(resolved, fetched):
        trust(record, _build(entry), _digest(path))
        target = _kept_path(downloads, entry)
        if target.exists():
            continue
        downloads.mkdir(parents=True, exist_ok=True)
        scratch = target.with_suffix(f".{uuid.uuid4().hex[:6]}.part")
        shutil.copyfile(path, scratch)
        os.replace(scratch, target)
        for older in downloads.glob(f"{entry['name']}-*-{entry['arch']}.zip"):
            if older != target:
                older.unlink(missing_ok=True)


def reuse_in(downloads: Path, resolved: Resolved, fetched: Path) -> None:
    """Put each archive an earlier build kept into the empty download folder. verify still
    opens each and checks its hash against the record."""
    for line in resolved.text.splitlines():
        entry = json.loads(line)
        kept = _kept_path(downloads, entry)
        if kept.is_file() and not kept.is_symlink():
            shutil.copyfile(kept, fetched / f"{entry['dir']}.zip")


def _tail(text: str, lines: int = 6) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def fetch_failed(text: str, context: FetchContext) -> NoReturn:
    if context.refused:
        raise DependencyError(
            f"a download was refused: {context.refused[0]} is not one of {', '.join(context.hosts)}"
        )
    raise DependencyError(f"the browser fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    said = next((x for x in text.splitlines() if x.startswith("relay-install:")), "")
    if said:
        raise DependencyError(said.removeprefix("relay-install:").strip())
    raise DependencyError(f"the browser install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    return f"{total / 1e6:.0f} MB of browser archives"


NOTE = "Chromium for Playwright is installed from the locked playwright-core."


def ecosystem(record: Path, environments: frozenset[str]) -> Ecosystem:
    """The ecosystem of the browser archives for `environments`, checked against the hashes
    kept in `record`, with the archives themselves kept beside it."""
    downloads = record.parent / DOWNLOADS
    return Ecosystem(
        name="playwright-browsers",
        environments=environments,
        reads=(),
        hosts=HOSTS,
        mount=MOUNT,
        path_dirs=(),
        variables={"PLAYWRIGHT_BROWSERS_PATH": MOUNT},
        choose=lambda files, committed: None,
        resolve=resolve,
        fetch=fetch,
        install=install,
        verify=lambda resolved, fetched: verify_in(record, resolved, fetched),
        accept=lambda resolved, fetched: accept_in(record, downloads, resolved, fetched),
        reuse=lambda resolved, fetched: reuse_in(downloads, resolved, fetched),
        fetch_failed=fetch_failed,
        install_failed=install_failed,
        oversize=oversize,
        note=NOTE,
    )
