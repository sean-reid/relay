import base64
import hashlib
import zipfile
from pathlib import Path

import pytest

from relay_controller import deps_tofu
from relay_controller.deps_tofu import TOFU, package_hashes, parse, read_lock, resolve, verify
from relay_controller.deps_types import DependencyError

ADDRESS = "registry.opentofu.org/hashicorp/null"
VERSION = "3.3.2"
FILES = {"terraform-provider-null_v3.3.2_x5": b"binary\n", "LICENSE.txt": b"MPL\n"}


def zipped(path: Path, files: dict[str, bytes] = FILES) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def h1_of(files: dict[str, bytes]) -> str:
    lines = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    )
    return "h1:" + base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()


def lock_text(address: str = ADDRESS, version: str = VERSION, *hashes: str) -> bytes:
    listed = "".join(f'    "{item}",\n' for item in hashes)
    return (
        f'# This file is maintained automatically by "tofu init".\n\n'
        f'provider "{address}" {{\n  version     = "{version}"\n  constraints = "~> 3.0"\n'
        f"  hashes = [\n{listed}  ]\n}}\n"
    ).encode()


def site(tmp_path: Path, zh: str | None = None, h1: str | None = None) -> tuple[Path, str]:
    """A download folder with one package, and the list for a lock that records the given hashes
    (the real ones when None)."""
    root = tmp_path / "fetched"
    archive = zipped(
        root
        / "registry.opentofu.org/hashicorp/null"
        / f"terraform-provider-null_{VERSION}_linux_arm64.zip"
    )
    real_zh, real_h1 = package_hashes(archive)
    return root, parse(
        deps_tofu.listing([(ADDRESS, VERSION, tuple(sorted({zh or real_zh, h1 or real_h1})))])
    ).text


def test_the_h1_hash_is_the_one_over_the_files_in_the_archive_and_zh_is_the_archives_sha256(
    tmp_path: Path,
) -> None:
    archive = zipped(tmp_path / "p.zip")
    zh, h1 = package_hashes(archive)
    assert zh == "zh:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    assert h1 == h1_of(FILES)


def test_a_lock_gives_each_provider_its_version_and_hashes() -> None:
    zh = "zh:" + "a" * 64
    h1 = h1_of(FILES)
    found = read_lock(lock_text(ADDRESS, VERSION, h1, zh))
    assert found == [(ADDRESS, VERSION, tuple(sorted((h1, zh))))]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            lock_text("example.com/acme/thing", "1.0.0", "zh:" + "a" * 64),
            "relay downloads providers only from",
        ),
        (lock_text(ADDRESS, "latest", "zh:" + "a" * 64), "no version it can use"),
        (lock_text(ADDRESS, VERSION), "no hashes"),
        (lock_text(ADDRESS, VERSION, "zh:short"), "no hashes, or one that is not a hash"),
        (
            lock_text("registry.opentofu.org/../x", VERSION, "zh:" + "a" * 64),
            "not a provider address",
        ),
        (b"\xff\xfe", "not UTF-8"),
    ],
)
def test_a_lock_that_cannot_be_used_is_refused_with_the_reason(data: bytes, message: str) -> None:
    with pytest.raises(DependencyError, match=message):
        read_lock(data)


def test_a_commit_with_its_own_mirror_wins_and_a_lock_alone_is_installed() -> None:
    files = {deps_tofu.LOCK: lock_text(ADDRESS, VERSION, "zh:" + "a" * 64)}
    assert deps_tofu.choose(files, lambda path: False) is not None
    assert deps_tofu.choose(files, lambda path: path == ".tofu-mirror") is None
    assert deps_tofu.choose({}, lambda path: False) is None
    assert ".tofu-mirror is committed" in deps_tofu.why_not(
        files, lambda path: path == ".tofu-mirror"
    )


def test_a_list_that_is_not_the_locks_is_refused() -> None:
    zh = "zh:" + "a" * 64
    chosen = deps_tofu.choose({deps_tofu.LOCK: lock_text(ADDRESS, VERSION, zh)}, lambda p: False)
    assert chosen is not None
    assert chosen.text is not None
    assert resolve(chosen, chosen.text).count == 1
    other = chosen.text.replace(VERSION, "3.3.3")
    with pytest.raises(DependencyError, match="does not match"):
        resolve(chosen, other)


def test_a_package_whose_hashes_the_lock_records_is_accepted(tmp_path: Path) -> None:
    root, text = site(tmp_path)
    assert verify(parse(text), root) == 1


def test_either_recorded_hash_is_enough(tmp_path: Path) -> None:
    real_h1 = h1_of(FILES)
    root, text = site(tmp_path, zh="zh:" + "0" * 64)
    assert real_h1 in text
    assert verify(parse(text), root) == 1


def test_a_package_that_matches_no_recorded_hash_is_refused(tmp_path: Path) -> None:
    root, text = site(tmp_path, zh="zh:" + "0" * 64, h1="h1:" + "A" * 43 + "=")
    with pytest.raises(DependencyError, match="does not match any hash"):
        verify(parse(text), root)


def test_a_tampered_package_is_refused_whatever_its_name(tmp_path: Path) -> None:
    root, text = site(tmp_path)
    archive = next(root.rglob("*.zip"))
    zipped(archive, {**FILES, "terraform-provider-null_v3.3.2_x5": b"changed\n"})
    with pytest.raises(DependencyError, match="does not match any hash"):
        verify(parse(text), root)


def test_a_missing_extra_linked_or_misplaced_package_is_refused(tmp_path: Path) -> None:
    root, text = site(tmp_path)
    resolved = parse(text)
    archive = next(root.rglob("*.zip"))
    (archive.parent / "terraform-provider-null_3.3.3_linux_arm64.zip").write_bytes(b"x")
    with pytest.raises(DependencyError, match="not a package the lock lists"):
        verify(resolved, root)
    (archive.parent / "terraform-provider-null_3.3.3_linux_arm64.zip").unlink()
    (root / "stray.zip").write_bytes(b"x")
    with pytest.raises(DependencyError, match="not a package the lock lists"):
        verify(resolved, root)
    (root / "stray.zip").unlink()
    link = archive.parent / "terraform-provider-null_3.3.2_linux_amd64.zip"
    link.symlink_to(archive)
    with pytest.raises(DependencyError, match="not a plain file"):
        verify(resolved, root)
    link.unlink()
    archive.unlink()
    with pytest.raises(DependencyError, match="was not downloaded"):
        verify(resolved, root)


def test_the_ecosystem_mounts_a_mirror_and_points_tofu_at_its_config() -> None:
    assert TOFU.environments == frozenset({"tofu@1"})
    assert TOFU.variables == {"TF_CLI_CONFIG_FILE": f"{deps_tofu.MOUNT}/tofu.tfrc"}
    assert f'path = "{deps_tofu.MOUNT}/mirror"' in deps_tofu.RC
    assert 'exclude = ["*/*/*"]' in deps_tofu.RC
    assert set(deps_tofu.HOSTS) >= {"registry.opentofu.org", "registry.terraform.io"}
