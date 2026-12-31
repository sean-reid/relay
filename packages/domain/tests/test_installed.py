from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from relay_domain import installed


def test_a_member_installed_apart_has_its_own_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installed, "version", {"relay-api": "1.2.3"}.__getitem__)
    assert installed.version_of("relay-api") == "1.2.3"


def test_a_member_inside_the_wheel_has_the_wheel_version(monkeypatch: pytest.MonkeyPatch) -> None:
    def only_the_wheel(name: str) -> str:
        if name != installed.WHEEL:
            raise PackageNotFoundError(name)
        return "4.5.6"

    monkeypatch.setattr(installed, "version", only_the_wheel)
    assert installed.version_of("relay-worker") == "4.5.6"


def test_a_checkout_packs_no_data() -> None:
    assert installed.packed("relay_controller", "_images") is None
    assert not installed.from_wheel()


def test_packed_data_is_found_beside_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "packed_example" / "_data").mkdir(parents=True)
    (tmp_path / "packed_example" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert installed.packed("packed_example", "_data") == tmp_path / "packed_example" / "_data"
    assert installed.packed("packed_example", "_absent") is None
    assert installed.packed("no_such_package_here", "_data") is None
