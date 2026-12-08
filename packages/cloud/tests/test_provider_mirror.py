"""The providers of a unit come from the mirror its run made, and nowhere else, with the lock files
as committed."""

from pathlib import Path

import ci_provider_mirror
import pytest

from aws_sandbox import MIRROR, install_mirror


def fake_mirror(tmp_path: Path) -> Path:
    mirror = tmp_path / "mirror"
    (mirror / ci_provider_mirror.HOSTS["tofu"]).mkdir(parents=True)
    return mirror


def test_a_sandbox_writes_the_mirror_into_both_command_line_files_and_makes_them_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = fake_mirror(tmp_path)
    monkeypatch.setenv(MIRROR, str(mirror))
    home = tmp_path / "sandbox-home"
    home.mkdir()
    install_mirror(home)
    for name in (".tofurc", ".terraformrc"):
        text = (home / name).read_text()
        assert text == ci_provider_mirror.config(mirror)
        assert not (home / name).stat().st_mode & 0o222


def test_a_sandbox_without_a_mirror_leaves_the_home_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(MIRROR, raising=False)
    home = tmp_path / "sandbox-home"
    home.mkdir()
    install_mirror(home)
    assert list(home.iterdir()) == []


def test_a_directory_that_holds_no_mirror_is_an_error_not_a_way_to_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MIRROR, str(tmp_path / "nowhere"))
    with pytest.raises(RuntimeError, match="holds no provider mirror"):
        install_mirror(tmp_path)
