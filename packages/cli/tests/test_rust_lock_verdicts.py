"""`agentctl init` and the controller read a Cargo.lock with one set of rules: the same locks pass
and the same locks are refused, with the same words."""

import pytest

from relay_cli.init_files import rust_lock
from relay_controller.deps_rust import choose
from relay_controller.deps_types import DependencyError
from repo_fixture import Repo

SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
H = "a" * 64
APP = '[[package]]\nname = "app"\nversion = "0.1.0"\n'
MANIFEST = b'[package]\nname = "app"\nversion = "0.1.0"\n'


def crate(
    name: str, source: str | None = SOURCE, sha: str | None = H, version: str = "1.0.0"
) -> str:
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
    text += f'source = "{source}"\n' if source else ""
    return text + (f'checksum = "{sha}"\n' if sha else "")


def lock(*packages: str, version: str = "version = 4\n") -> bytes:
    return (version + APP + "".join(packages)).encode()


LOCKS = {
    "v4": lock(crate("serde")),
    "v3": lock(crate("serde"), version="version = 3\n"),
    "v2": lock(crate("serde"), version="version = 2\n"),
    "v1": lock(crate("serde"), version=""),
    "v5": lock(crate("serde"), version="version = 5\n"),
    "none": lock(),
    "path only, v1": lock(version=""),
    "git only": lock(crate("g", "git+https://example.com/g", None), version="version = 2\n"),
    "git beside crates.io": lock(crate("serde"), crate("g", "git+https://example.com/g", None)),
    "other registry": lock(crate("serde"), crate("p", "registry+https://example.com/index")),
    "no checksum": lock(crate("serde", sha=None)),
    "short checksum": lock(crate("serde", sha="a" * 63)),
    "twice": lock(crate("serde"), crate("serde")),
    "odd name": lock(crate("serde"), crate("a b")),
    "huge version": lock(crate("serde", version="1" * 5000 + ".0.0")),
    "not toml": b"version = [[[",
    "not utf-8": b"\xff\xfe\x00",
    "deep": b"a = " + b"[" * 50_000,
}


@pytest.mark.parametrize("case", sorted(LOCKS))
def test_the_cli_and_the_controller_give_the_same_verdict_on_a_lock(case: str, repo: Repo) -> None:
    raw = LOCKS[case]
    repo.write("Cargo.lock", raw)
    repo.commit("lock")
    seen = rust_lock(repo.root)
    try:
        choose({"Cargo.lock": raw, "Cargo.toml": MANIFEST}, lambda path: False)
        refused = None
    except DependencyError as error:
        refused = str(error)
    assert seen == (refused or "")
