"""What the host checks of a Go download, which files are asked for, and how failures read."""

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from relay_controller import deps_go
from relay_controller.deps_go import GO, more
from relay_controller.deps_go_fetch import escape, hash1, info_text, mod_hash
from relay_controller.deps_types import MAX_MORE, Chosen, DependencyError, FetchContext, Resolved

Module = tuple[str, str, bytes | None, bytes]


def members(module: str, version: str, body: bytes) -> list[tuple[str, bytes]]:
    prefix = f"{module}@{version}/"
    return [(prefix + "go.mod", b"module " + module.encode() + b"\n"), (prefix + "a.go", body)]


def archive(module: str, version: str, body: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in members(module, version, body):
            z.writestr(name, data)
    return out.getvalue()


def listed(*modules: Module) -> tuple[Resolved, dict[str, bytes]]:
    """The resolved list for (module, version, archive body or None, go.mod bytes), and the files
    a proxy would have sent for it."""
    lines, files = "", {}
    for module, version, body, gomod in modules:
        folder = f"{escape(module)}/@v/{escape(version)}"
        zipped = "-"
        if body is not None:
            digests = [
                (n, hashlib.sha256(d).hexdigest()) for n, d in members(module, version, body)
            ]
            zipped = hash1(digests)
            files[f"{folder}.zip"] = archive(module, version, body)
        files[f"{folder}.mod"] = gomod
        files[f"{folder}.info"] = info_text(version).encode()
        lines += f"{module} {version} {zipped} {mod_hash(gomod)}\n"
    return deps_go.resolve(Chosen("go", text=lines), lines), files


def lay(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


X = ("example.com/x", "v1.0.0", b"package a\n", b"module example.com/x\n")


def test_a_download_that_matches_the_list_is_accepted_and_the_archives_counted(
    tmp_path: Path,
) -> None:
    found, files = listed(
        ("example.com/Big", "v1.0.0-RC1", b"package a\n", b"module example.com/Big\n"),
        ("example.com/pin", "v1.0.0", None, b"module example.com/pin\n"),
    )
    lay(tmp_path, files)
    assert deps_go.verify(found, tmp_path) == 1


@pytest.mark.parametrize(
    ("damage", "says"),
    [
        ("archive", "the archive does not match go.sum"),
        ("mod", "the go.mod does not match go.sum"),
        ("info", "the .info does not match go.sum"),
        ("missing", "did not come"),
        ("extra", "is not in the lock"),
        ("folder", "is not in the lock"),
        ("link", "is not a plain file"),
    ],
)
def test_the_host_check_is_strict_over_the_whole_folder(
    tmp_path: Path, damage: str, says: str
) -> None:
    found, files = listed(X)
    lay(tmp_path, files)
    base = tmp_path / "example.com" / "x" / "@v"
    if damage == "archive":
        (base / "v1.0.0.zip").write_bytes(archive("example.com/x", "v1.0.0", b"package b\n"))
    elif damage == "mod":
        (base / "v1.0.0.mod").write_bytes(b"module example.com/other\n")
    elif damage == "info":
        (base / "v1.0.0.info").write_text("{}")
    elif damage == "missing":
        (base / "v1.0.0.zip").unlink()
    elif damage == "extra":
        (base / "v1.0.0.part").write_bytes(b"x")
    elif damage == "folder":
        (tmp_path / "elsewhere").mkdir()
    else:
        (base / "v1.0.0.zip").unlink()
        (base / "v1.0.0.zip").symlink_to("/etc/passwd")
    with pytest.raises(DependencyError, match=says):
        deps_go.verify(found, tmp_path)


def test_an_archive_with_a_path_that_climbs_out_is_refused_by_the_host_check_too(
    tmp_path: Path,
) -> None:
    found, files = listed(X)
    lay(tmp_path, files)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("example.com/x@v1.0.0/../../pwn", b"x")
    (tmp_path / "example.com" / "x" / "@v" / "v1.0.0.zip").write_bytes(out.getvalue())
    with pytest.raises(DependencyError, match="holds the path"):
        deps_go.verify(found, tmp_path)


WORK = b"go 1.27\n\nuse (\n\t./a\n\t./b\n)\n"


def test_a_workspace_names_its_members_files_and_a_repository_its_nested_modules() -> None:
    assert more({"go.work": WORK}, list) == ("a/go.mod", "a/go.sum", "b/go.mod", "b/go.sum")
    tracked = ["go.mod", "z/go.mod", "a/b/c/go.mod", "a/go.mod", "x/testdata/go.mod", "main.go"]
    assert more({"go.mod": b""}, lambda: tracked) == (
        "a/go.mod",
        "a/go.sum",
        "z/go.mod",
        "z/go.sum",
        "a/b/c/go.mod",
        "a/b/c/go.sum",
    )


def test_a_workspace_member_outside_the_commit_is_not_asked_for() -> None:
    work = {"go.work": b"go 1.27\n\nuse (\n\t../x\n\t./a\n)\n"}
    assert more(work, list) == ("a/go.mod", "a/go.sum")


def test_the_optional_nested_modules_are_cut_at_the_limit_and_the_required_ones_are_refused() -> (
    None
):
    tracked = [f"m{i:03}/go.mod" for i in range(100)]
    assert len(more({"go.mod": b""}, lambda: tracked)) == MAX_MORE
    with pytest.raises(DependencyError, match=r"100 modules and no root go\.mod or go\.work"):
        more({}, lambda: tracked)


def test_a_vendor_directory_in_the_commit_reads_nothing_more() -> None:
    tracked = ["vendor/modules.txt", "go.mod", "a/go.mod"]
    assert more({"go.mod": b""}, lambda: tracked) == ()
    assert more({"go.work": WORK}, lambda: tracked) == ()


def test_a_fetch_that_ended_without_saying_why_is_read_from_what_the_proxy_refused() -> None:
    context = FetchContext(["evil.test:443"], "", GO.hosts, {}, lambda step: "")
    with pytest.raises(DependencyError, match=r"evil.test:443 is not one of proxy.golang.org"):
        deps_go.fetch_failed("", context)
    with pytest.raises(DependencyError, match="the fetch failed: Traceback"):
        deps_go.fetch_failed("Traceback", FetchContext([], "", GO.hosts, {}, lambda step: ""))


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("verifying example.com/x@v1.0.0: checksum mismatch\n\tdownloaded: h1:a", "example.com/x@"),
        ("go: unzip /m/x.zip: x@v1/readme: case-insensitive file name collision", "unpacked"),
        ("go: something else", "the install failed: go: something else"),
    ],
)
def test_an_install_that_go_refuses_says_which_archive(text: str, says: str) -> None:
    with pytest.raises(DependencyError, match=says):
        deps_go.install_failed(text)


def test_the_largest_archives_are_named_when_the_download_is_too_big(tmp_path: Path) -> None:
    _, files = listed(
        X, ("example.com/y", "v2.0.0", b"package a\n" * 1000, b"module example.com/y\n")
    )
    lay(tmp_path, files)
    said = deps_go.oversize(tmp_path, 3_000_000)
    assert said.startswith("3 MB; the largest are example.com/y (0 MB), example.com/x")
