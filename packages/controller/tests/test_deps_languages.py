"""What every registered ecosystem has to have, run over all of them: the shared guard, the rule
of three timeouts, the cache key, the notes, the hosts of an outage notice, and the rules for
files that are not plain. A new ecosystem fails these until it is given a case."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from deps_all import Case, cases
from deps_support import MapSource, commit_source

import relay_controller.deps as deps_module
from relay_controller.deps import ECOSYSTEMS, Dependencies, cache_key, how_made, read_files
from relay_controller.deps_build import Builder
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    DependencyTimeoutError,
    Ecosystem,
    FetchContext,
    Installed,
    Resolved,
)
from relay_controller.environments import ENVIRONMENTS, Sandboxes, note_of

NAMES = [eco.name for eco in ECOSYSTEMS]
PROGRAMS = {
    "node": "deps_node_run.py",
    "node-browser": "deps_node_run.py",
    "go": "deps_go_fetch.py",
    "rust": "deps_crates.py",
    "tofu": "deps_tofu_fetch.py",
}
WORDS = 140
ENVIRONMENT_WORDS = 160


class Image:
    def image_id(self) -> str:
        return "sha256:" + "1" * 64


class Anywhere(Sandboxes):
    """Every environment is the same stand-in image, so no container or build is needed."""

    def __init__(self) -> None:
        super().__init__()

    def get(self, name: str) -> Any:
        return Image()


@pytest.fixture(params=NAMES)
def case(request: pytest.FixtureRequest) -> Case:
    return cases()[request.param]


def swap(eco: Ecosystem, **fields: Any) -> Ecosystem:
    return replace(eco, **fields)


def env_of(eco: Ecosystem) -> str:
    return sorted(eco.environments)[0]


def prepared(case: Case, tmp_path: Path, files: dict[str, bytes] | None = None) -> None:
    deps = Dependencies(tmp_path / "cache", [case.ecosystem])
    with deps.prepare(Anywhere(), MapSource(files or case.files), [env_of(case.ecosystem)]):
        pass


@pytest.fixture(autouse=True)
def platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_module, "platform", lambda: "linux/aarch64")


def test_every_registered_ecosystem_has_a_case_here_and_no_two_share_an_environment() -> None:
    assert sorted(cases()) == sorted(NAMES)
    environments = [env for eco in ECOSYSTEMS for env in eco.environments]
    assert len(environments) == len(set(environments))
    assert set(environments) <= set(ENVIRONMENTS)


def test_the_lock_of_each_case_is_chosen(case: Case) -> None:
    source = MapSource(case.files)
    found = read_files(case.ecosystem, source)
    assert set(found) == set(case.files)
    chosen = case.ecosystem.choose(found, source.committed)
    assert chosen is not None
    assert chosen.kind


def test_an_outage_of_any_language_names_that_languages_own_hosts(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        raise DependencyOutageError("the registry answered 503", network=True)

    monkeypatch.setattr(Builder, "build", down)
    with pytest.raises(DependencyOutageError) as caught:
        prepared(case, tmp_path)
    assert caught.value.hosts == case.ecosystem.hosts
    notice = caught.value.notice()
    assert all(host in notice for host in case.ecosystem.hosts)
    assert notice.endswith("relay tries again")
    others = {host for eco in ECOSYSTEMS for host in eco.hosts} - set(case.ecosystem.hosts)
    assert not any(host in notice for host in others)


def test_a_timeout_of_any_language_is_an_outage_until_the_third_in_a_row(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        raise DependencyTimeoutError("the fetch timed out", network=True)

    monkeypatch.setattr(Builder, "build", slow)
    for _ in range(2):
        with pytest.raises(DependencyTimeoutError):
            prepared(case, tmp_path)
    with pytest.raises(DependencyError, match="timed out 3 times in a row") as caught:
        prepared(case, tmp_path)
    assert not isinstance(caught.value, DependencyOutageError)


def boom(*args: object) -> Any:
    raise ZeroDivisionError("odd")


@pytest.mark.parametrize("hook", ["choose", "more", "why_not"])
def test_an_unexpected_exception_in_any_language_names_the_files(
    case: Case, tmp_path: Path, capsys: pytest.CaptureFixture[str], hook: str
) -> None:
    ecosystem = swap(case.ecosystem, **{hook: boom})
    if hook == "why_not":
        ecosystem = replace(ecosystem, choose=lambda files, committed: None)
    deps = Dependencies(tmp_path / "cache", [ecosystem])
    with (
        pytest.raises(DependencyError, match="could not be read") as caught,
        deps.prepare(Anywhere(), MapSource(case.files), [env_of(ecosystem)]),
    ):
        pass
    read = ", ".join(read_files(case.ecosystem, MapSource(case.files)))
    assert str(caught.value) == f"{read} could not be read"
    assert "ZeroDivisionError" in capsys.readouterr().err


@pytest.mark.parametrize("hook", ["resolve", "verify"])
def test_an_unexpected_exception_while_building_any_language_is_an_author_error(
    case: Case, tmp_path: Path, hook: str
) -> None:
    ecosystem = swap(case.ecosystem, **{hook: boom})
    if hook == "verify":
        ecosystem = replace(
            ecosystem, resolve=lambda chosen, text: Resolved("x", frozenset({"a"}), "d" * 64)
        )
    names = tuple(case.files)
    builder = Builder(None, ecosystem, files=names)  # type: ignore[arg-type]
    builder._fetch = lambda resolved, fetched: None  # type: ignore[method-assign]
    builder._install = lambda *a: pytest.fail("installed")  # type: ignore[method-assign]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(DependencyError) as caught:
        builder.build(Chosen("x", text="text"), work)
    what = (
        ", ".join(names) if hook == "resolve" else f"the packages downloaded for {', '.join(names)}"
    )
    assert str(caught.value) == f"{what} could not be read"


def key(ecosystem: Ecosystem) -> str:
    return cache_key(
        ecosystem,
        env_of(ecosystem),
        "sha256:" + "1" * 64,
        "linux/aarch64",
        {"lock": b"lock"},
        Chosen("x", text="t"),
    )


def test_the_cache_key_of_any_language_covers_every_file_of_each_of_its_steps(
    case: Case,
) -> None:
    ecosystem = case.ecosystem
    empty = Resolved("", frozenset(), hashlib.sha256(b"").hexdigest())
    before = key(ecosystem)
    assert before == key(ecosystem)
    for step in ("fetch", "install"):
        original = getattr(ecosystem, step)
        names = original(empty).files
        assert names, (ecosystem.name, step)
        for name in names:

            def changed(resolved: Resolved, original: Any = original, name: str = name) -> Any:
                made = original(resolved)
                return replace(made, files={**made.files, name: made.files[name] + b"\n#"})

            assert key(swap(ecosystem, **{step: changed})) != before, (ecosystem.name, step, name)


def test_python_has_no_program_file_so_its_key_covers_the_list_it_is_given_and_the_commands() -> (
    None
):
    python = next(eco for eco in ECOSYSTEMS if eco.name == "python")
    empty = Resolved("", frozenset(), hashlib.sha256(b"").hexdigest())
    assert set(python.fetch(empty).files) == {"requirements.txt"}
    assert set(python.install(empty).files) == {"requirements.txt"}
    assert "pip" in json.dumps(how_made(python, Chosen("x")))


@pytest.mark.parametrize("name", sorted(PROGRAMS))
def test_the_cache_key_changes_when_the_downloader_or_unpacker_file_does(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ecosystem = next(eco for eco in ECOSYSTEMS if eco.name == name)
    filename = PROGRAMS[name]
    before = key(ecosystem)
    source = Path(deps_module.__file__).with_name(filename)
    assert hashlib.sha256(source.read_bytes()).hexdigest() in json.dumps(
        how_made(ecosystem, Chosen("x"))
    )
    real = Path.read_bytes

    def edited(self: Path) -> bytes:
        data = real(self)
        return data + b"\n# edited\n" if self.name == filename else data

    monkeypatch.setattr(Path, "read_bytes", edited)
    assert key(ecosystem) != before


def test_every_ecosystem_note_is_one_short_paragraph_with_its_count(case: Case) -> None:
    note = case.ecosystem.note
    assert 40 <= len(note.split()) <= WORDS
    assert note.strip() == note
    assert note.isprintable()
    assert "{count}" in note
    assert note.format(count=7).count("7") >= 1
    for other in ECOSYSTEMS:
        if other.name != case.ecosystem.name:
            assert other.mount not in note


def test_every_environment_note_stays_within_the_same_cap() -> None:
    assert all(len(env.note.split()) <= ENVIRONMENT_WORDS for env in ENVIRONMENTS.values())


def fixed(case: Case, tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    deps = Dependencies(tmp_path / "cache", [case.ecosystem])
    said: list[str] = []
    deps.say = said.append
    source = commit_source(tmp_path, **kwargs)
    with deps.prepare(Anywhere(), source, [env_of(case.ecosystem)]) as found:
        return {"found": dict(found), "said": said}


def test_a_repository_with_no_lock_is_left_alone_in_every_language(
    case: Case, tmp_path: Path
) -> None:
    got = fixed(case, tmp_path, files={"README.md": "nothing"})
    assert got == {"found": {}, "said": []}


@pytest.mark.parametrize("how", ["link", "directory", "submodule"])
def test_a_file_that_is_not_a_plain_file_counts_as_absent_in_every_language(
    case: Case, tmp_path: Path, how: str
) -> None:
    strict = set(case.strict)
    for path in case.ecosystem.reads:
        if path in strict:
            continue
        sub = tmp_path / f"{how}-{path.replace('/', '_')}"
        sub.mkdir()
        parent: dict[str, dict[str, Any]] = {
            "link": {"links": {path: "elsewhere"}},
            "directory": {"directories": (path,)},
            "submodule": {"gitlinks": (path,)},
        }
        kwargs = parent[how]
        got = fixed(case, sub, files={"elsewhere": "x"}, **kwargs)
        assert got == {"found": {}, "said": []}, path


def test_a_lock_that_is_not_a_plain_file_is_refused_in_every_language(
    case: Case, tmp_path: Path
) -> None:
    for path in case.strict:
        sub = tmp_path / path.replace("/", "_")
        sub.mkdir()
        files = {k: v for k, v in case.files.items() if k != path}
        with pytest.raises(DependencyError, match="not a regular file"):
            fixed(case, sub, files={**files, "real.lock": "x"}, links={path: "real.lock"})


def test_a_committed_copy_of_the_packages_wins_and_says_so(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not case.committed:
        pytest.skip("this language has no committed copy that wins")

    def built(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        pytest.fail("the lock was installed from over a committed copy")

    monkeypatch.setattr(Builder, "build", built)
    got = fixed(case, tmp_path, files={**case.files, **case.committed})
    assert got["found"] == {}
    assert len(got["said"]) == 1
    assert "is not used, so its" in got["said"][0]
    assert "committed" in got["said"][0]


def test_an_install_cannot_be_given_to_another_languages_environment() -> None:
    installed = {
        eco.name: Installed(eco, "k" * 64, "d" * 64, 1, Path("/tree"), "i" * 64)
        for eco in ECOSYSTEMS
    }
    for eco in ECOSYSTEMS:
        for other in ECOSYSTEMS:
            if other is eco:
                Sandboxes().bound({env_of(eco): installed[eco.name]})
                continue
            with pytest.raises(ValueError, match=f"the {eco.name} install is for"):
                Sandboxes().bound({env_of(other): installed[eco.name]})


def test_an_install_leaves_the_worker_the_tree_limits_of_its_environment(case: Case) -> None:
    installed = Installed(case.ecosystem, "k" * 64, "d" * 64, 1, Path("/tree"), "i" * 64)
    for name in case.ecosystem.environments:
        size = "2 GB" if name.startswith("lean") else "256 MB"
        assert f"more than {size} or 20,000 entries to the tree" in note_of(name, installed)


def test_no_two_languages_read_the_same_file() -> None:
    others = [eco for eco in ECOSYSTEMS if eco.name != "node-browser"]
    reads = [path for eco in others for path in eco.reads]
    assert len(reads) == len(set(reads))
    node = {eco.name: eco for eco in ECOSYSTEMS}
    assert node["node-browser"].reads == node["node"].reads
    assert not node["node-browser"].environments & node["node"].environments


SIZES = {"256m": "256 MB", "512m": "512 MB", "1g": "1 GB", "2g": "2 GB", "3g": "3 GB"}


def test_each_note_states_the_limits_and_names_of_its_environment(case: Case) -> None:
    ecosystem = case.ecosystem
    environment = ENVIRONMENTS[env_of(case.ecosystem)]
    note = ecosystem.note
    assert f"/tmp ({SIZES[environment.tmp_size]})" in note
    assert f"/home/sandbox ({SIZES[environment.home_size]})" in note
    assert f"limited to {SIZES[environment.memory]}" in note
    assert "no .git" in note
    for name, value in ecosystem.variables.items():
        if name + "=" in note:
            assert f"{name}={value}" in note
    assert ecosystem.mount in note or ecosystem.name in ("python", "node", "node-browser", "rust")


def test_the_variables_a_note_tells_the_agent_to_leave_alone_are_set() -> None:
    by_name = {eco.name: eco for eco in ECOSYSTEMS}
    go = {**ENVIRONMENTS["go@1.27"].env, **by_name["go"].variables}
    assert go["GOFLAGS"] == "-mod=readonly"
    assert go["GOPROXY"] == "off"
    assert go["GOMODCACHE"] == by_name["go"].mount
    node = ENVIRONMENTS["node@26"].env
    assert {"CI", "NODE_OPTIONS", "NPM_CONFIG_CACHE"} <= set(node)
    rust = ENVIRONMENTS["rust@1.100"].env
    assert all(name.startswith("CARGO_") for name in rust)
    assert "target goes in /tmp/target" in by_name["rust"].note
    assert rust["CARGO_TARGET_DIR"] == "/tmp/target"


@pytest.mark.parametrize("name", NAMES)
def test_a_committed_node_modules_does_not_stop_the_lock_and_other_folders_do_not_either(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases()[name]
    built: list[str] = []

    def build(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        built.append(self._eco.name)
        return {"empty": True, "digest": "d" * 64, "count": 0, "bytes": 0}

    monkeypatch.setattr(Builder, "build", build)
    for folder in ("node_modules", "target", ".venv", "site-packages"):
        sub = tmp_path / folder
        sub.mkdir()
        got = fixed(case, sub, files=case.files, directories=(folder,))
        assert got["said"] == []
    assert built == [name] * 4


def test_another_package_managers_lock_alone_is_left_alone_and_said_once(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not case.foreign:
        pytest.skip("this language reads no other package manager's lock")

    def built(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        pytest.fail("installed from another package manager's lock")

    monkeypatch.setattr(Builder, "build", built)
    manifest = {"package.json": b'{"dependencies": {"a": "1"}}'}
    got = fixed(case, tmp_path, files={**manifest, **case.foreign})
    assert got["found"] == {}
    assert len(got["said"]) == 1
    assert "installs only from package-lock.json or npm-shrinkwrap.json" in got["said"][0]


@pytest.mark.parametrize("how", ["link", "oversized", "submodule"])
def test_a_nested_file_that_cannot_be_read_refuses_the_install_only_where_the_language_says_so(
    tmp_path: Path, how: str
) -> None:
    case = cases()["go"]
    nested = "a/go.mod"
    extra: dict[str, dict[str, Any]] = {
        "link": {"links": {nested: "go.sum"}},
        "oversized": {},
        "submodule": {"gitlinks": (nested,)},
    }
    files: dict[str, bytes | str] = dict(case.files)
    if how == "oversized":
        files[nested] = b"#" * (9 << 20)
    source = commit_source(tmp_path, files, **extra[how])
    found = read_files(case.ecosystem, source)
    assert nested not in found
    assert set(case.files) <= set(found)
    assert case.ecosystem.more_optional
    strict = replace(case.ecosystem, more_optional=False)
    with pytest.raises(DependencyError, match=r"not a regular file|over 8 MiB"):
        read_files(strict, source)
    assert [eco.name for eco in ECOSYSTEMS if eco.more_optional] == ["go"]


VENDORED = b'[source.crates-io]\nreplace-with = "v"\n[source.v]\ndirectory = "vendor"\n'


@pytest.mark.parametrize(
    "config",
    [
        b"[source",
        b'[source.crates-io]\nreplace-with = "v"\n[source.v]\ndirectory = "/abs"\n',
        b'[source.crates-io]\nreplace-with = "v"\n[source.v]\ndirectory = 3\n',
        b"source = 1\n",
        b"\xff\xfe",
    ],
    ids=["broken", "outside", "not text", "not a table", "not utf-8"],
)
def test_rust_says_nothing_about_a_configuration_it_cannot_read_and_does_not_raise(
    config: bytes,
) -> None:
    rust = cases()["rust"]
    files = {**rust.files, ".cargo/config.toml": config}
    assert rust.ecosystem.why_not(files, lambda path: path == "vendor") == ""


def test_rust_only_says_a_lock_was_set_aside_when_the_lock_was_the_reason() -> None:
    rust = cases()["rust"]
    committed = lambda path: path == "vendor"  # noqa: E731
    files = {**rust.files, ".cargo/config.toml": VENDORED}
    assert rust.ecosystem.choose(files, committed) is None
    assert "replaces the crate sources" in rust.ecosystem.why_not(files, committed)
    plain = {
        **files,
        "Cargo.lock": b'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n',
    }
    assert rust.ecosystem.choose(plain, committed) is None
    assert rust.ecosystem.why_not(plain, committed) == ""
    assert rust.ecosystem.why_not(rust.files, committed) == ""


def test_each_note_keeps_the_fact_a_worker_needs_that_the_code_makes_true() -> None:
    by_name = {eco.name: eco for eco in ECOSYSTEMS}
    assert "default groups, no extras" in by_name["python"].note
    chosen = by_name["python"].choose(cases()["python"].files, lambda path: False)
    assert chosen is not None
    assert chosen.export is not None
    export = " ".join(chosen.export.argv)
    assert "--all-extras" not in export
    assert "--no-dev" not in export
    assert "Locked commands run through npx and npm scripts, not PATH" in by_name["node"].note
    assert by_name["node"].path_dirs == ()
    assert "cgo is off" in by_name["go"].note
    assert {**ENVIRONMENTS["go@1.27"].env, **by_name["go"].variables}["CGO_ENABLED"] == "0"
    assert "Build scripts run in your builds" in by_name["rust"].note
    assert by_name["rust"].path_dirs == ()


OUTAGE_TEXT = {"python": "ProxyError: connection broken", "rust": "Connection reset by peer"}


@pytest.mark.parametrize("name", sorted(OUTAGE_TEXT))
def test_a_language_that_reads_its_downloaders_text_calls_a_dropped_connection_the_networks(
    name: str,
) -> None:
    ecosystem = next(eco for eco in ECOSYSTEMS if eco.name == name)
    context = FetchContext([], "linux/aarch64", ecosystem.hosts, {}, lambda step: "")
    with pytest.raises(DependencyOutageError) as caught:
        ecosystem.fetch_failed(OUTAGE_TEXT[name], context)
    assert caught.value.network
    assert str(caught.value)


def test_every_language_that_reads_its_downloaders_text_is_listed_here() -> None:
    reads_text = {
        eco.name
        for eco in ECOSYSTEMS
        if eco.fetch_failed.__module__
        in ("relay_controller.deps_python", "relay_controller.deps_rust")
    }
    assert reads_text == set(OUTAGE_TEXT)


@pytest.mark.parametrize(
    ("where", "suffix"),
    [
        ("linux/aarch64", ""),
        ("linux/x86_64", " (checked here for linux/x86_64; workers run linux/aarch64)"),
    ],
)
def test_an_author_error_says_which_platform_it_was_found_on_when_it_is_not_the_workers(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, suffix: str
) -> None:
    def refuse(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        raise DependencyError(f"{self._what} has no entry for x")

    monkeypatch.setattr(deps_module, "platform", lambda: where)
    monkeypatch.setattr(Builder, "build", refuse)
    with pytest.raises(DependencyError) as caught:
        prepared(case, tmp_path)
    read = ", ".join(read_files(case.ecosystem, MapSource(case.files)))
    assert str(caught.value) == f"{read} has no entry for x{suffix}"
