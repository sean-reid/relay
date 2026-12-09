"""The archive hash against Go's own, on archives that are awkward to read. The expected hashes are
what the Go in the image computed for the same bytes."""

import struct
import zlib
from pathlib import Path

import pytest

from relay_controller import deps_go
from relay_controller.deps_go import verify
from relay_controller.deps_go_fetch import RefusedError, info_text, mod_hash, zip_hash
from relay_controller.deps_types import Chosen, DependencyError

UTF8 = 0x800
Entry = tuple[bytes, bytes, int, int]


def raw_zip(entries: list[Entry]) -> bytes:
    """A zip written by hand from (name bytes, data, flag bits, method), so a name can be any bytes."""
    body, central = b"", b""
    for name, data, flags, method in entries:
        payload = data
        if method == 8:
            packer = zlib.compressobj(wbits=-15)
            payload = packer.compress(data) + packer.flush()
        offset = len(body)
        crc = zlib.crc32(data)
        sizes = (len(payload), len(data), len(name), 0)
        body += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, method, 0, 0x21, crc, *sizes)
        body += name + payload
        central += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50, 20, 20, flags, method, 0, 0x21, crc, *sizes[:3], 0, 0, 0, 0, 0x81A40000, offset,
        )  # fmt: skip
        central += name
    end = struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central), len(body), 0
    )
    return body + central + end


def entries(n: int, *more: Entry) -> list[Entry]:
    prefix = f"example.com/c{n}@v1.0.0/".encode()
    return [
        (prefix + b"go.mod", b"module x\n", 0, 0),
        *[(prefix + a, b, c, d) for a, b, c, d in more],
    ]


# (case number, extra entries, the hash Go reports for it)
ACCEPTED = {
    "a deflated file": (0, [(b"a.go", b"package a\n", 0, 8)], "h1:JlgquMnwo3C6A5uhG12pTpWtoFpbMtYV6AaZWbeQfws="),
    "a name with the UTF-8 flag": (4, [("café.go".encode(), b"x", UTF8, 0)], "h1:UMXes+XUc85K3teTz6aNbCTQx0boz4fa1lq/ZtHqHfg="),
    "a name with a space": (8, [(b"a b.go", b"x", 0, 0)], "h1:86Wav67VdOlm3ti3oEx8zNmVjRDYBVIpU/3iCPkrVVU="),
    "an empty file": (9, [(b"empty.txt", b"", 0, 0)], "h1:7r1rzLc+IP9zDf+JcKnoBtynuaJ9X9Y/2+vgZmhED44="),
}  # fmt: skip

REFUSED = {
    "a directory entry": (1, [(b"sub/", b"", 0, 0), (b"sub/a.go", b"x", 0, 0)], "directory entry"),
    "a newline in a name": (2, [(b"a\nb.go", b"x", 0, 0)], "NUL or a newline"),
    "a NUL in a name": (3, [(b"a\x00b.go", b"x", 0, 0)], "NUL or a newline"),
    "a non-ASCII name without the flag": (5, [("café.go".encode(), b"x", 0, 0)], "without the UTF-8 flag"),
    "a Latin-1 name without the flag": (7, [(b"caf\xe9.go", b"x", 0, 0)], "without the UTF-8 flag"),
    "a name that is not UTF-8 with the flag": (6, [(b"caf\xe9.go", b"x", UTF8, 0)], "cannot be read"),
    "an encrypted file": (10, [(b"secret.go", b"x", 1, 0)], "cannot be read"),
    "an unknown compression method": (11, [(b"a.go", b"x", 0, 99)], "cannot be read"),
}  # fmt: skip


def write(tmp_path: Path, n: int, data: bytes) -> Path:
    path = tmp_path / f"c{n}.zip"
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("name", ACCEPTED)
def test_the_hash_is_the_one_go_computes_for_the_same_archive(tmp_path: Path, name: str) -> None:
    n, extra, goes = ACCEPTED[name]
    path = write(tmp_path, n, raw_zip(entries(n, *extra)))
    assert zip_hash(path, f"example.com/c{n}", "v1.0.0") == goes


@pytest.mark.parametrize("name", REFUSED)
def test_what_go_hashes_differently_or_not_at_all_is_refused_naming_the_module(
    tmp_path: Path, name: str
) -> None:
    n, extra, says = REFUSED[name]
    path = write(tmp_path, n, raw_zip(entries(n, *extra)))
    with pytest.raises(RefusedError, match=rf"example\.com/c{n} v1\.0\.0 .*{says}"):
        zip_hash(path, f"example.com/c{n}", "v1.0.0")


def damaged(n: int) -> dict[str, bytes]:
    good = raw_zip(entries(n, (b"a.go", b"package a\n" * 50, 0, 8)))
    middle = good.index(b"example.com/c%d@v1.0.0/a.go" % n) + len(
        b"example.com/c%d@v1.0.0/a.go" % n
    )
    return {
        "a truncated archive": good[: len(good) // 2],
        "a damaged compressed stream": good[:middle] + b"\xff\xff\xff\xff" + good[middle + 4 :],
        "a damaged checksum": good.replace(
            struct.pack("<I", zlib.crc32(b"package a\n" * 50)), b"\0\0\0\0"
        ),
        "no archive at all": b"<html>captive portal</html>",
        "an empty file": b"",
    }


@pytest.mark.parametrize(
    "name",
    [
        "a truncated archive",
        "a damaged compressed stream",
        "a damaged checksum",
        "no archive at all",
        "an empty file",
    ],
)
def test_an_archive_that_cannot_be_read_is_a_refusal_that_names_the_module(
    tmp_path: Path, name: str
) -> None:
    path = write(tmp_path, 20, damaged(20)[name])
    with pytest.raises(RefusedError, match=r"example\.com/c20 v1\.0\.0"):
        zip_hash(path, "example.com/c20", "v1.0.0")


def test_the_host_check_refuses_the_same_archives_naming_the_module(tmp_path: Path) -> None:
    listed = f"example.com/c21 v1.0.0 h1:{'A' * 43}= {mod_hash(b'module x' + chr(10).encode())}\n"
    found = deps_go.resolve(Chosen("go", text=listed), listed)
    folder = tmp_path / "example.com" / "c21" / "@v"
    folder.mkdir(parents=True)
    (folder / "v1.0.0.mod").write_bytes(b"module x\n")
    (folder / "v1.0.0.info").write_text(info_text("v1.0.0"))
    for data in (
        raw_zip(entries(21, (b"sub/", b"", 0, 0))),
        raw_zip(entries(21, (b"secret.go", b"x", 1, 0))),
        damaged(21)["a damaged compressed stream"],
    ):
        (folder / "v1.0.0.zip").write_bytes(data)
        with pytest.raises(DependencyError, match=r"example\.com/c21 v1\.0\.0"):
            verify(found, tmp_path)
