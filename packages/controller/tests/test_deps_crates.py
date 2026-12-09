import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from relay_controller import deps_crates
from relay_controller.deps_crates import CrateError, unpack
from relay_controller.deps_rust import SCRIPT

ROOT = "demo-1.0.0"


def crate(
    entries: dict[str, bytes | tarfile.TarInfo | tuple[tarfile.TarInfo, bytes]],
    *,
    manifest: bool = True,
) -> bytes:
    """A gzipped tar the way cargo package writes one: every path below `demo-1.0.0/`."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        items = dict(entries)
        if manifest:
            items.setdefault(f"{ROOT}/Cargo.toml", b'[package]\nname = "demo"\n')
        for name, value in items.items():
            if isinstance(value, bytes):
                info = tarfile.TarInfo(name)
                info.size = len(value)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(value))
            elif isinstance(value, tuple):
                tar.addfile(value[0], io.BytesIO(value[1]))
            else:
                tar.addfile(value)
    return buffer.getvalue()


def attempt(tmp_path: Path, data: bytes, digest: str | None = None) -> Path:
    archive = tmp_path / "demo-1.0.0.crate"
    archive.write_bytes(data)
    out = tmp_path / "vendor"
    out.mkdir(exist_ok=True)
    unpack(str(archive), "demo", "1.0.0", digest or hashlib.sha256(data).hexdigest(), str(out))
    return out / ROOT


def special(name: str, kind: bytes, link: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    return info


def test_a_crate_unpacks_with_the_checksums_cargo_reads(tmp_path: Path) -> None:
    body = b"pub fn one() -> u8 { 1 }\n"
    data = crate(
        {f"{ROOT}/src/lib.rs": body, f"{ROOT}/src/": special(f"{ROOT}/src", tarfile.DIRTYPE)}
    )
    placed = attempt(tmp_path, data)
    assert (placed / "src" / "lib.rs").read_bytes() == body
    sums = json.loads((placed / ".cargo-checksum.json").read_text())
    assert sums["package"] == hashlib.sha256(data).hexdigest()
    assert sums["files"]["src/lib.rs"] == hashlib.sha256(body).hexdigest()
    assert set(sums["files"]) == {"Cargo.toml", "src/lib.rs"}


def test_a_file_keeps_only_its_owner_execute_bit(tmp_path: Path) -> None:
    info = tarfile.TarInfo(f"{ROOT}/run.sh")
    info.size, info.mode = 2, 0o4777
    placed = attempt(tmp_path, crate({f"{ROOT}/run.sh": (info, b"x\n")}))
    assert (placed / "run.sh").stat().st_mode & 0o7777 == 0o755


@pytest.mark.parametrize(
    ("name", "says"),
    [
        ("../escape.txt", "outside"),
        (f"{ROOT}/../escape.txt", "outside"),
        ("/etc/passwd", "not allowed"),
        (f"{ROOT}/a/../../b", "outside"),
        (f"{ROOT}//x", "outside"),
        (f"{ROOT}/./x", "outside"),
        ("other-1.0.0/x", "outside"),
        (f"{ROOT}\\evil", "not allowed"),
        (f"{ROOT}/new\nline", "not allowed"),
    ],
)
def test_a_path_that_leaves_the_crate_is_refused(tmp_path: Path, name: str, says: str) -> None:
    with pytest.raises(CrateError, match=says):
        attempt(tmp_path, crate({name: b"x"}))
    assert not (tmp_path / "escape.txt").exists()


@pytest.mark.parametrize(
    "kind",
    [
        special(f"{ROOT}/link", tarfile.SYMTYPE, "/etc/passwd"),
        special(f"{ROOT}/link", tarfile.SYMTYPE, "../../up"),
        special(f"{ROOT}/link", tarfile.LNKTYPE, f"{ROOT}/Cargo.toml"),
        special(f"{ROOT}/dev", tarfile.CHRTYPE),
        special(f"{ROOT}/dev", tarfile.BLKTYPE),
        special(f"{ROOT}/pipe", tarfile.FIFOTYPE),
    ],
)
def test_a_link_or_device_is_refused(tmp_path: Path, kind: tarfile.TarInfo) -> None:
    with pytest.raises(CrateError, match="not a file"):
        attempt(tmp_path, crate({kind.name: kind}))


def test_a_symlink_cannot_carry_a_later_write_out(tmp_path: Path) -> None:
    link = special(f"{ROOT}/sub", tarfile.SYMTYPE, str(tmp_path / "outside"))
    (tmp_path / "outside").mkdir()
    with pytest.raises(CrateError):
        attempt(tmp_path, crate({f"{ROOT}/sub": link, f"{ROOT}/sub/pwned": b"x"}))
    assert list((tmp_path / "outside").iterdir()) == []


def test_two_entries_that_differ_only_in_case_are_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="two entries"):
        attempt(tmp_path, crate({f"{ROOT}/src/Lib.rs": b"1", f"{ROOT}/src/lib.rs": b"2"}))


def test_two_directories_that_differ_only_in_case_are_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="two entries"):
        attempt(tmp_path, crate({f"{ROOT}/Src/a.rs": b"1", f"{ROOT}/src/b.rs": b"2"}))


def test_a_name_in_two_unicode_forms_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="two entries"):
        attempt(tmp_path, crate({f"{ROOT}/café": b"1", f"{ROOT}/café": b"2"}))


def test_the_same_path_twice_is_refused(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for body in (b"a", b"b"):
            info = tarfile.TarInfo(f"{ROOT}/Cargo.toml")
            info.size = 1
            tar.addfile(info, io.BytesIO(body))
    with pytest.raises(CrateError, match="two entries"):
        attempt(tmp_path, buffer.getvalue())


def test_a_file_with_something_below_it_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="two entries"):
        attempt(tmp_path, crate({f"{ROOT}/a": b"1", f"{ROOT}/a/b": b"2"}))


def test_a_crate_cannot_bring_its_own_checksum_file(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="its own"):
        attempt(tmp_path, crate({f"{ROOT}/.cargo-checksum.json": b'{"files":{},"package":"x"}'}))


def test_a_crate_without_a_manifest_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match=r"no Cargo\.toml"):
        attempt(tmp_path, crate({f"{ROOT}/src/lib.rs": b"x"}, manifest=False))


def test_bytes_that_do_not_match_the_lock_are_refused_before_any_file_is_written(
    tmp_path: Path,
) -> None:
    with pytest.raises(CrateError, match="does not match the checksum"):
        attempt(tmp_path, crate({}), "0" * 64)
    assert not (tmp_path / "vendor" / ROOT / "Cargo.toml").exists()


def test_something_that_is_not_a_gzipped_tar_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CrateError, match="not a readable crate"):
        attempt(tmp_path, b"not a crate")


def test_a_size_bomb_stops_at_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_crates, "MAX_UNPACKED_BYTES", 1 << 20)
    data = crate({f"{ROOT}/big{i}": bytes(400 << 10) for i in range(40)})
    assert len(data) < 64 << 10
    with pytest.raises(CrateError, match="unpacks to over"):
        attempt(tmp_path, data)
    written = sum(p.stat().st_size for p in (tmp_path / "vendor").rglob("*") if p.is_file())
    assert written <= 1 << 20


def test_one_file_over_the_limit_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_crates, "MAX_UNPACKED_BYTES", 1 << 20)
    with pytest.raises(CrateError, match="unpacks to over"):
        attempt(tmp_path, crate({f"{ROOT}/big": bytes(8 << 20)}))
    assert not (tmp_path / "vendor" / ROOT / "big").exists()


def test_many_small_entries_stop_at_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_crates, "MAX_MEMBERS", 50)
    with pytest.raises(CrateError, match="entries"):
        attempt(tmp_path, crate({f"{ROOT}/f{i}": b"x" for i in range(60)}))


def test_the_script_unpacks_a_list_and_writes_the_source_replacement(tmp_path: Path) -> None:
    data = crate({f"{ROOT}/src/lib.rs": b"x"})
    digest = hashlib.sha256(data).hexdigest()
    crates, mount = tmp_path / "crates", tmp_path / "mount"
    crates.mkdir()
    mount.mkdir()
    (crates / "demo-1.0.0.crate").write_bytes(data)
    listing = tmp_path / "crates.txt"
    listing.write_text(f"demo 1.0.0 sha256:{digest}\n")
    run = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "unpack", str(listing), str(crates), str(mount)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert (mount / "vendor" / ROOT / "src" / "lib.rs").is_file()
    config = (mount / "config.toml").read_text()
    assert 'replace-with = "relay-vendor"' in config
    assert f'directory = "{mount}/vendor"' in config


def test_the_script_reports_a_refused_crate_by_name_and_exits_nonzero(tmp_path: Path) -> None:
    data = crate({f"{ROOT}/../x": b"x"})
    digest = hashlib.sha256(data).hexdigest()
    crates, mount = tmp_path / "crates", tmp_path / "mount"
    crates.mkdir()
    mount.mkdir()
    (crates / "demo-1.0.0.crate").write_bytes(data)
    listing = tmp_path / "crates.txt"
    listing.write_text(f"demo 1.0.0 sha256:{digest}\n")
    run = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "unpack", str(listing), str(crates), str(mount)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 1
    assert "outside demo-1.0.0/" in run.stderr
    assert not (mount / "config.toml").exists()


@pytest.mark.parametrize(
    "line",
    [
        "demo 1.0.0 sha256:" + "a" * 63,
        "demo 1.0 sha256:" + "a" * 64,
        "../demo 1.0.0 sha256:" + "a" * 64,
        "demo 1.0.0 md5:" + "a" * 64,
        "demo 1.0.0;touch-x sha256:" + "a" * 64,
    ],
)
def test_a_malformed_list_line_is_refused(tmp_path: Path, line: str) -> None:
    listing = tmp_path / "crates.txt"
    listing.write_text(line + "\n")
    with pytest.raises((CrateError, ValueError)):
        deps_crates.read_list(str(listing))


def test_an_entry_whose_name_is_not_valid_utf8_is_refused_with_the_crate_named(
    tmp_path: Path,
) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo(f"{ROOT}/caf")
        info.name = f"{ROOT}/caf\udce9"
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(
        CrateError, match=r"demo 1\.0\.0 has an entry whose name is not valid UTF-8"
    ):
        attempt(tmp_path, buffer.getvalue())
    assert not list((tmp_path / "vendor" / ROOT).rglob(".cargo-checksum.json"))


def sparse_header(name: str, size: int) -> bytes:
    """A GNU header of type S with an empty sparse map, as a hole-filled file is stored."""
    info = tarfile.TarInfo(name)
    info.size = size
    raw = bytearray(info.tobuf(tarfile.GNU_FORMAT))
    raw[156] = ord("S")
    raw[148:156] = b" " * 8
    raw[148:156] = f"{sum(raw):06o}\0 ".encode()
    return bytes(raw)


def test_a_sparse_entry_is_refused_with_the_crate_named(tmp_path: Path) -> None:
    plain = tarfile.TarInfo(f"{ROOT}/Cargo.toml").tobuf(tarfile.GNU_FORMAT)
    body = plain + sparse_header(f"{ROOT}/hole", 512) + bytes(512) + bytes(1024)
    with pytest.raises(CrateError, match=r"demo 1\.0\.0 has the sparse entry"):
        attempt(tmp_path, gzip.compress(body))
    assert not (tmp_path / "vendor" / ROOT / "hole").exists()
