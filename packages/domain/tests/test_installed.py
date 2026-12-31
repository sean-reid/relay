from importlib.metadata import PackageNotFoundError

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
