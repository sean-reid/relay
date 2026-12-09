import hashlib
import stat
import subprocess
import zipfile
from collections.abc import Callable
from pathlib import Path

import ci_provider_mirror as mirror
import pytest

LOCKS = mirror.read_locks()


def package(directory: Path, kind: str, version: str, files: dict[str, bytes]) -> Path:
    target = mirror.current_platform()
    archive = directory / f"terraform-provider-{kind}_{version}_{target}.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o755 << 16
            opened.writestr(info, data)
    return archive


def lock_for(
    files: dict[str, bytes], tmp_path: Path
) -> dict[tuple[str, str], tuple[str, set[str]]]:
    made = tmp_path / "made"
    made.mkdir(exist_ok=True)
    archive = package(made, "aws", "6.74.0", files)
    unpacked = tmp_path / "unpacked"
    mirror.unpack(archive, unpacked)
    zipped = "zh:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    return {("hashicorp", "aws"): ("6.74.0", {zipped, mirror.dirhash(unpacked)})}


def fetch(files: dict[str, bytes]) -> Callable[[str, Path, str, Path], None]:
    def get(binary: str, directory: Path, target: str, out: Path) -> None:
        host = out / mirror.HOSTS[binary] / "hashicorp" / "aws"
        host.mkdir(parents=True)
        package(host, "aws", "6.74.0", files)

    return get


FILES = {"terraform-provider-aws_v6.74.0_x5": b"binary", "LICENSE.txt": b"text"}


def test_the_locks_name_the_providers_the_cloud_tests_install() -> None:
    assert LOCKS[("hashicorp", "aws")][0] == "6.74.0"
    assert LOCKS[("hashicorp", "random")][0] == "3.9.1"
    assert any(entry.startswith("zh:") for entry in LOCKS[("hashicorp", "aws")][1])
    assert any(entry.startswith("h1:") for entry in LOCKS[("hashicorp", "aws")][1])


def test_a_package_that_matches_the_lock_is_unpacked_into_a_read_only_mirror(
    tmp_path: Path,
) -> None:
    done = mirror.build(
        tmp_path / "mirror", lock_for(FILES, tmp_path), fetch(FILES), ["tofu", "terraform"]
    )
    target = mirror.current_platform()
    for host in mirror.HOSTS.values():
        folder = done / host / "hashicorp" / "aws" / "6.74.0" / target
        binary = folder / "terraform-provider-aws_v6.74.0_x5"
        assert binary.read_bytes() == b"binary"
        assert binary.stat().st_mode & stat.S_IXUSR
        assert not binary.stat().st_mode & stat.S_IWUSR
        assert not folder.stat().st_mode & stat.S_IWUSR
    assert not any(path.suffix == ".zip" for path in done.rglob("*"))
    mirror.unseal(done)


def test_a_package_the_lock_does_not_list_is_refused(tmp_path: Path) -> None:
    locks = lock_for(FILES, tmp_path)
    other = {**FILES, "terraform-provider-aws_v6.74.0_x5": b"changed"}
    with pytest.raises(mirror.MirrorError, match="do not list"):
        mirror.build(tmp_path / "mirror", locks, fetch(other), ["tofu"])


def test_a_mirror_with_nothing_in_it_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(mirror.MirrorError, match="empty"):
        mirror.build(tmp_path / "mirror", lock_for(FILES, tmp_path), lambda *a: None, ["tofu"])


def test_a_download_is_tried_again_and_then_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mirror, "PAUSE", 0.0)
    calls: list[list[str]] = []

    class Done:
        def __init__(self, code: int) -> None:
            self.returncode = code
            self.stderr = "Client.Timeout exceeded"

    def run(command: list[str], **options: object) -> Done:
        calls.append(command)
        return Done(1 if len(calls) < 3 else 0)

    monkeypatch.setattr(subprocess, "run", run)
    mirror.download("tofu", tmp_path, "linux_amd64", tmp_path / "out")
    assert len(calls) == 3
    calls.clear()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done(1))
    with pytest.raises(mirror.MirrorError, match="could not download"):
        mirror.download("tofu", tmp_path, "linux_amd64", tmp_path / "out")


def test_the_cli_configuration_installs_from_the_mirror_and_from_nowhere_else() -> None:
    text = mirror.config(Path("/m"))
    assert 'filesystem_mirror {\n    path = "/m"' in text
    assert "direct" not in text
    assert text.count("provider_installation") == 1
