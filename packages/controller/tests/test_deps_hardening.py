"""What a hostile or broken lock, download or registry may do to the install, in no container."""

import contextlib
import shutil
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from deps_support import PYPROJECT, MapSource, commit_source, lock, sha

import relay_controller.deps as deps_module
from relay_controller import deps_python
from relay_controller.deps import Dependencies
from relay_controller.deps_build import Builder
from relay_controller.deps_python import OUTAGE, PYTHON, choose, parse, verify
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    DependencyTimeoutError,
    Resolved,
)
from relay_controller.environments import Sandboxes

H = "a" * 64
LONG = 5 << 20


def pick(files: dict[str, bytes]) -> Chosen | None:
    return choose(files, lambda path: False)


@pytest.mark.parametrize(
    "text",
    [
        "a==1 " + " ".join([f"--hash=sha256:{H}"] * (LONG // 80)),
        "a==1 ; " + "x " * (LONG // 2),
        "a" * LONG,
        "a==1 --hash=sha256:" + "a" * LONG,
        "a==1 ; python_version >= '3' " + " " * LONG + "#",
        "a \\\n" * (LONG // 4),
        "a==1 --hash=sha256:" + "a" * 64 + " --hash=" * (LONG // 8),
        "a==1 ; x" + (" --hash=sha256:" + "a" * 64) * (LONG // 83) + " junk",
    ],
    ids=["hashes", "marker", "name", "hash", "spaces", "continuations", "marks", "quadratic"],
)
def test_a_very_long_line_is_refused_at_once(text: str) -> None:
    started = time.monotonic()
    with pytest.raises(DependencyError):
        parse(text)
    assert time.monotonic() - started < 10


def test_an_entry_with_too_many_hashes_is_refused() -> None:
    def entry(count: int) -> str:
        return "a==1 " + " ".join(f"--hash=sha256:{i:064x}" for i in range(count)) + "\n"

    with pytest.raises(DependencyError, match="over 512 hashes"):
        parse(entry(513))
    assert parse(entry(512)).count == 1


@pytest.mark.parametrize(
    "text",
    [
        b"package = 1",
        b"package = [1]",
        b"package = {}",
        b"[[package]]\n",
        b"[[package]]\nname = 3\n",
        b'[[package]]\nname = "x"\nsource = 3\n',
        b'[[package]]\nname = "x"\nsource = { registry = "https://pypi.org/simple" }\n',
        b'[[package]]\nname = "x"\nversion = 1\nsource = { registry = "https://pypi.org/simple" }\n',
        b'[[package]]\nname = "x"\nversion = "1"\nwheels = "x"\n'
        b'source = { registry = "https://pypi.org/simple" }\n',
        b'[[package]]\nname = "x"\nversion = "1"\nwheels = [1]\n'
        b'source = { registry = "https://pypi.org/simple" }\n',
        b'[[package]]\nname = "x"\nversion = "1"\nwheels = [{ url = 3 }]\n'
        b'source = { registry = "https://pypi.org/simple" }\n',
        b"requires-python = 3",
        b'requires-python = ">=3.' + b"9" * 4000 + b'"',
        b"\xff\xfe\x00",
        b"a = " + b"[" * 60000 + b"]" * 60000,
        b"[" * 60000,
        b"a = " + b"{b = " * 5000 + b"1" + b"}" * 5000,
    ],
    ids=[
        "package-is-a-number",
        "package-holds-a-number",
        "package-is-a-table",
        "package-is-empty",
        "name-is-a-number",
        "source-is-a-number",
        "no-version",
        "version-is-a-number",
        "wheels-is-text",
        "wheels-holds-a-number",
        "wheel-url-is-a-number",
        "requires-is-a-number",
        "requires-is-huge",
        "not-utf-8",
        "deep-array",
        "open-brackets",
        "deep-inline-tables",
    ],
)
def test_a_malformed_lock_is_a_dependency_error_and_nothing_else(text: bytes) -> None:
    with contextlib.suppress(DependencyError):
        pick({"uv.lock": text, "pyproject.toml": PYPROJECT})


def boom(error: Exception) -> Any:
    def raise_it(*args: object) -> Any:
        raise error

    return raise_it


@pytest.mark.parametrize(
    ("hook", "error"),
    [
        ("choose", ZeroDivisionError("zero")),
        ("more", RecursionError("deep")),
        ("why_not", KeyError("missing")),
    ],
)
def test_an_unexpected_exception_from_an_ecosystem_names_the_file_and_logs_the_type(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hook: str, error: Exception
) -> None:
    ecosystem = replace(PYTHON, **{hook: boom(error)})
    files = {"requirements.txt": b"plain\n"} if hook == "why_not" else {"uv.lock": b"x"}
    if hook == "why_not":
        ecosystem = replace(ecosystem, choose=lambda files, committed: None)
    deps = Dependencies(tmp_path / "cache", [ecosystem])
    with (
        pytest.raises(DependencyError, match=r"(uv\.lock|requirements\.txt) could not be read"),
        deps.prepare(Sandboxes(), MapSource(files), ["shell@project"]),
    ):
        pass
    assert type(error).__name__ in capsys.readouterr().err


@pytest.mark.parametrize("hook", ["resolve", "verify"])
def test_an_unexpected_exception_while_building_is_an_author_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hook: str
) -> None:
    ecosystem = replace(PYTHON, **{hook: boom(IndexError("odd"))})
    builder = Builder(None, ecosystem)  # type: ignore[arg-type]
    builder._fetch = lambda resolved, fetched: None  # type: ignore[method-assign]
    builder._install = lambda *a: pytest.fail("installed")  # type: ignore[method-assign]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(DependencyError, match="could not be read"):
        builder.build(Chosen("requirements", text=f"a==1 --hash=sha256:{H}\n"), work)
    assert "IndexError" in capsys.readouterr().err


GOOD = f"pkg==1.0 --hash=sha256:{H}\n"


def prepared(source: object, tmp_path: Path) -> tuple[dict[str, Any], list[str]]:
    said: list[str] = []
    deps = Dependencies(tmp_path / "cache", say=said.append)
    with deps.prepare(Sandboxes(), source, ["shell@project"]) as found:  # type: ignore[arg-type]
        return dict(found), said


@pytest.mark.parametrize(
    "case",
    ["link", "directory", "submodule", "oversized", "pyproject link", "pyproject directory"],
)
def test_a_file_that_is_not_a_plain_file_counts_as_absent(tmp_path: Path, case: str) -> None:
    other = {"other.txt": GOOD}
    big = b"#" * (9 << 20)
    make = {
        "link": lambda: commit_source(tmp_path, other, links={"requirements.txt": "other.txt"}),
        "directory": lambda: commit_source(tmp_path, directories=("requirements.txt",)),
        "submodule": lambda: commit_source(tmp_path, gitlinks=("requirements.txt",)),
        "oversized": lambda: commit_source(tmp_path, {"requirements.txt": big}),
        "pyproject link": lambda: commit_source(
            tmp_path, other, links={"pyproject.toml": "other.txt"}
        ),
        "pyproject directory": lambda: commit_source(tmp_path, directories=("pyproject.toml",)),
    }
    source = make[case]()
    found, said = prepared(source, tmp_path)
    assert found == {}
    assert said == []


@pytest.mark.parametrize("case", ["link", "directory", "submodule", "oversized"])
def test_a_uv_lock_that_needs_a_file_that_is_not_plain_is_refused(
    tmp_path: Path, case: str
) -> None:
    files: dict[str, bytes | str] = {"uv.lock": lock({})}
    extra: dict[str, dict[str, Any]] = {
        "link": {"links": {"pyproject.toml": "uv.lock"}},
        "directory": {"directories": ("pyproject.toml",)},
        "submodule": {"gitlinks": ("pyproject.toml",)},
        "oversized": {},
    }
    if case == "oversized":
        files["pyproject.toml"] = b"#" * (9 << 20)
    source = commit_source(tmp_path, files, **extra[case])
    with pytest.raises(DependencyError, match=r"without a usable pyproject\.toml"):
        prepared(source, tmp_path)


def test_a_uv_lock_that_is_not_a_plain_file_is_refused(tmp_path: Path) -> None:
    source = commit_source(
        tmp_path,
        {"pyproject.toml": PYPROJECT, "real.lock": lock({})},
        links={"uv.lock": "real.lock"},
    )
    with pytest.raises(DependencyError, match="not a regular file"):
        prepared(source, tmp_path)


@pytest.mark.parametrize(
    ("extra", "says"),
    [
        ("-r other.txt", "line 2: the option -r"),
        ("-e .", "line 2: the option -e"),
        ("--index-url https://example.com/simple", "line 2: the option --index-url"),
        ("--extra-index-url https://example.com/simple", "--extra-index-url"),
        ("plain", "line 2: plain is not pinned"),
        ("git+https://example.com/x.git", "line 2"),
        ("x==1.0", "line 2: x==1.0 has no sha256 hash"),
    ],
)
def test_a_requirements_file_with_some_hashes_and_something_else_is_not_used_and_says_why(
    tmp_path: Path, extra: str, says: str
) -> None:
    source = commit_source(tmp_path, {"requirements.txt": GOOD + extra + "\n"})
    found, said = prepared(source, tmp_path)
    assert found == {}
    assert len(said) == 1
    assert said[0].startswith("requirements.txt is not used, so its packages are not installed")
    assert says in said[0]


def test_a_requirements_file_without_any_hash_is_absent_and_silent(tmp_path: Path) -> None:
    source = commit_source(tmp_path, {"requirements.txt": "pytest\nrequests>=2\n-r other.txt\n"})
    found, said = prepared(source, tmp_path)
    assert (found, said) == ({}, [])


@pytest.mark.parametrize(
    "text",
    [
        "WARNING: Retrying (Retry(total=1)) after connection broken by 'ProxyError'",
        "ConnectionError: HTTPSConnectionPool(host='pypi.org')",
        "Max retries exceeded with url: /simple/x/",
        "503 Server Error: Service Unavailable for url: https://pypi.org/simple/x/",
        "502 Bad Gateway",
        "504 Gateway Time-out",
        "Read timed out. (read timeout=30)",
        "Temporary failure in name resolution",
        "HTTP error 500 while getting https://files.pythonhosted.org/x",
    ],
)
def test_a_real_network_failure_is_read_as_an_outage(text: str) -> None:
    assert OUTAGE.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "Downloading torch-2.1.0-cp312-manylinux1_x86_64.whl (503 kB)",
        "Collecting six==1.503.2",
        "Downloading relaytest_pkg-1.0-py3-none-any.whl (1.50 MB)",
        "x==5.0.4 requires y>=502",
        "the file is 500 bytes",
        "Package timed out-of-tree is fine",
    ],
)
def test_a_size_or_a_version_number_is_not_an_outage(text: str) -> None:
    assert OUTAGE.search(text) is None


def zipped(path: Path, entries: dict[str, bytes], *, deflate: bool = True) -> Path:
    method = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
    with zipfile.ZipFile(path, "w", method) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def listing(*paths: Path) -> Any:
    return parse(
        "".join(f"p{i}==1 --hash=sha256:{sha(p.read_bytes())}\n" for i, p in enumerate(paths))
    )


def test_wheels_are_hashed_in_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = zipped(
        tmp_path / "a-1-py3-none-any.whl", {"a/__init__.py": b"x" * (3 << 20)}, deflate=False
    )
    listed = listing(path)

    def refuse(self: Path) -> bytes:
        raise AssertionError("the whole wheel was read into memory")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert verify(listed, tmp_path) == 1


def test_a_wheel_that_expands_enormously_is_refused_from_its_central_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_python, "MAX_UNPACKED", 10 << 20)
    bomb = zipped(tmp_path / "bomb-1-py3-none-any.whl", {"bomb/zeros.bin": b"\0" * (40 << 20)})
    assert bomb.stat().st_size < 1 << 20
    with pytest.raises(DependencyError, match=r"unpack to over 10 MiB.*bomb-1-py3-none-any\.whl"):
        verify(listing(bomb), tmp_path)


def test_wheels_that_declare_too_many_entries_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_python, "MAX_ENTRIES", 5)
    many = zipped(tmp_path / "many-1-py3-none-any.whl", {f"m/{i}.py": b"" for i in range(10)})
    with pytest.raises(DependencyError, match="unpack to over"):
        verify(listing(many), tmp_path)


def test_a_wheel_with_more_entries_than_a_zip_counts_in_sixteen_bits_is_refused(
    tmp_path: Path,
) -> None:
    many = zipped(tmp_path / "huge-1-py3-none-any.whl", {f"h/{i}": b"" for i in range(66_000)})
    with pytest.raises(DependencyError, match="holds more than 65534 entries"):
        verify(listing(many), tmp_path)


def test_a_download_that_is_not_a_zip_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "x-1-py3-none-any.whl"
    path.write_bytes(b"not a zip at all" * 10)
    with pytest.raises(DependencyError, match="not a valid wheel"):
        verify(listing(path), tmp_path)


def test_the_declared_sizes_are_checked_before_anything_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_python, "MAX_UNPACKED", 10 << 20)
    bomb = zipped(tmp_path / "bomb-1-py3-none-any.whl", {"bomb/zeros.bin": b"\0" * (40 << 20)})
    builder = Builder(None, PYTHON)  # type: ignore[arg-type]

    def fetch(resolved: Any, fetched: Path) -> None:
        (fetched / bomb.name).write_bytes(bomb.read_bytes())

    builder._fetch = fetch  # type: ignore[method-assign]
    builder._install = lambda *a: pytest.fail("the install started")  # type: ignore[method-assign]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(DependencyError, match="unpack to over"):
        builder.build(Chosen("requirements", text=listing(bomb).text), work)


class Image:
    def image_id(self) -> str:
        return "sha256:" + "1" * 64


def timing_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]) -> Any:
    """A function that asks for an install whose build gives `outcomes` in turn. It takes `again`:
    whether to remove what the last success left, so that the build is asked for again."""
    monkeypatch.setattr(deps_module, "platform", lambda: "linux/aarch64")
    steps = iter(outcomes)

    def build(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        outcome = next(steps)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[no-any-return]

    monkeypatch.setattr(Builder, "build", build)
    deps = Dependencies(tmp_path / "cache")
    files = {"uv.lock": lock({}), "pyproject.toml": PYPROJECT}

    def attempt(again: bool = False) -> None:
        if again:
            for entry in (tmp_path / "cache" / "entries").iterdir():
                shutil.rmtree(entry)
        with deps.prepare(Sandboxes(Image()), MapSource(files), ["shell@project"]):
            pass

    return attempt


def test_a_timeout_is_an_outage_until_it_has_happened_three_times_in_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = timing_out(tmp_path, monkeypatch, [DependencyTimeoutError("the fetch timed out")] * 6)
    for _ in range(2):
        with pytest.raises(DependencyTimeoutError) as caught:
            attempt()
        assert caught.value.hosts == ("pypi.org", "files.pythonhosted.org")
    with pytest.raises(DependencyError, match="timed out 3 times in a row"):
        attempt()
    with pytest.raises(
        DependencyError, match="timed out 3 times in a row, so it will not be tried again"
    ):
        attempt()


def test_a_success_ends_the_count_of_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = {"empty": True, "digest": "d" * 64, "count": 0, "bytes": 0}
    timeout = DependencyTimeoutError("timed out")
    attempt = timing_out(tmp_path, monkeypatch, [timeout, timeout, done, timeout, timeout, timeout])
    for _ in range(2):
        with pytest.raises(DependencyTimeoutError):
            attempt()
    attempt()
    for _ in range(2):
        with pytest.raises(DependencyTimeoutError):
            attempt(again=True)
    with pytest.raises(DependencyError, match="3 times in a row"):
        attempt()


def test_a_registry_that_is_down_stays_an_outage_however_often_it_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = DependencyOutageError("the registry answered 503", network=True)
    attempt = timing_out(tmp_path, monkeypatch, [down] * 12)
    for _ in range(12):
        with pytest.raises(DependencyOutageError) as caught:
            attempt()
        assert not isinstance(caught.value, DependencyTimeoutError)
    assert (
        "could not be downloaded from pypi.org and files.pythonhosted.org" in caught.value.notice()
    )
    assert caught.value.notice().endswith("relay tries again")


def test_the_notice_of_an_outage_that_is_not_the_networks_does_not_blame_the_registry() -> None:
    assert "downloaded" not in DependencyOutageError("the machine").notice()


def test_an_install_that_has_timed_out_three_times_is_not_built_a_fourth_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    timeout = DependencyTimeoutError("the fetch timed out after 900 seconds")
    attempt = timing_out(tmp_path, monkeypatch, [timeout] * 3)
    real = Builder.build

    def counted(self: Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        calls.append(1)
        return real(self, chosen, work)

    monkeypatch.setattr(Builder, "build", counted)
    for _ in range(2):
        with pytest.raises(DependencyTimeoutError):
            attempt()
    with pytest.raises(DependencyError, match="timed out 3 times in a row"):
        attempt()
    assert len(calls) == 3
    for _ in range(3):
        with pytest.raises(DependencyError, match=r"900 seconds; the same install has timed out 3"):
            attempt()
    assert len(calls) == 3


def test_a_builder_names_the_lock_files_in_what_it_refuses() -> None:
    names = ("uv.lock", "pyproject.toml")
    builder = Builder(None, PYTHON, files=names)  # type: ignore[arg-type]
    with pytest.raises(DependencyError) as caught:
        builder.resolved(Chosen("requirements", text="plain==1.0\n"))
    assert str(caught.value).startswith("line 1:")

    def explode(chosen: Chosen, text: str) -> Resolved:
        raise ZeroDivisionError

    boom = Builder(None, replace(PYTHON, resolve=explode), files=names)  # type: ignore[arg-type]
    with pytest.raises(DependencyError, match=r"^uv\.lock, pyproject\.toml could not be read$"):
        boom.resolved(Chosen("requirements", text="x"))
