"""The pin parsers and compatibility rules, over the contents real repositories carry."""

import pytest

from relay_cli.init_pins import (
    IndeterminatePinError,
    UnreadablePinError,
    go_admits,
    go_pin,
    lean_admits,
    lean_pin,
    node_admits,
    node_pin,
    python_admits,
    python_pin,
    rust_admits,
    rust_pin,
)


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("leanprover/lean4:v4.36.0\n", "4.36.0"),
        ("leanprover/lean4:4.36.0", "4.36.0"),
        ("leanprover/lean4:v4.37.0-rc1\n", "4.37.0-rc1"),
        ("leanprover/lean4:stable\n", "stable"),
        ("leanprover/lean4-nightly:nightly-2025-01-01\n", "nightly-2025-01-01"),
    ],
)
def test_lean_pin_is_the_text_after_the_colon(text: str, version: str) -> None:
    assert lean_pin(text) == version


def test_an_empty_lean_toolchain_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        lean_pin("\n")


@pytest.mark.parametrize(
    ("pinned", "ok"),
    [("4.36.0", True), ("4.35.0", False), ("4.37.0-rc1", False), ("stable", False)],
)
def test_lean_wants_the_exact_toolchain(pinned: str, ok: bool) -> None:
    assert lean_admits(pinned, "4.36.0") is ok


TOML = '[toolchain]\nchannel = "1.85.0"\ncomponents = ["rustfmt", "clippy"]\nprofile = "minimal"\n'


@pytest.mark.parametrize(
    ("text", "channel"),
    [
        ("1.85.0\n", "1.85.0"),
        ("# pinned for CI\nnightly-2024-05-01\n", "nightly-2024-05-01"),
        (TOML, "1.85.0"),
        ('[toolchain]\nchannel = "stable"\n', "stable"),
    ],
)
def test_rust_pin_is_the_channel(text: str, channel: str) -> None:
    assert rust_pin(text) == channel


@pytest.mark.parametrize("text", ["", '[toolchain]\ncomponents = ["rustfmt"]\n', "[toolchain\n"])
def test_a_rust_toolchain_without_a_channel_is_unreadable(text: str) -> None:
    with pytest.raises(UnreadablePinError):
        rust_pin(text)


@pytest.mark.parametrize(
    ("pinned", "ok"),
    [
        ("1.85.0", True),
        ("1.100", True),
        ("1.100.1", True),
        ("1.100.2", False),
        ("1.101.0", False),
        ("2.0.0", False),
        ("stable", True),
        ("stable-x86_64-unknown-linux-gnu", True),
        ("1.85.0-aarch64-apple-darwin", True),
        ("beta", False),
        ("nightly", False),
        ("nightly-2024-05-01", False),
    ],
)
def test_rust_admits_a_channel_or_version_at_most_the_sandbox(pinned: str, ok: bool) -> None:
    assert rust_admits(pinned, "1.100.1") is ok


def test_a_rust_channel_that_is_no_version_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        rust_admits("latest", "1.100.1")


GO_MOD = "module example.com/toy\n\ngo 1.22.3 // minimum\n\ntoolchain go1.23.1\n\nrequire (\n)\n"


def test_go_pin_is_the_go_line_and_the_toolchain_line() -> None:
    assert go_pin(GO_MOD) == "1.22.3 toolchain 1.23.1"
    assert go_pin("module x\n\ngo 1.21\n") == "1.21"
    assert go_pin("module x\n\ngo 1.21\ntoolchain default\n") == "1.21"


def test_a_go_mod_without_a_go_line_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        go_pin("module example.com/toy\n")


@pytest.mark.parametrize(
    ("pinned", "ok"),
    [
        ("1.21", True),
        ("1.22.3", True),
        ("1.27", True),
        ("1.27.4", True),
        ("1.27.5", False),
        ("1.28", False),
        ("1.28rc1", False),
        ("1.27rc1", True),
        ("2.0", False),
        ("1.22.3 toolchain 1.23.1", True),
        ("1.22.3 toolchain 1.27.4", True),
        ("1.22.3 toolchain 1.27.5", False),
        ("1.22 toolchain 1.28.0", False),
    ],
)
def test_go_admits_a_go_line_and_toolchain_at_most_the_image(pinned: str, ok: bool) -> None:
    assert go_admits(pinned, "1.27.4") is ok


def test_a_go_version_that_is_no_version_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        go_admits("latest", "1.27.4")


PACKAGE = '{\n  "name": "toy",\n  "engines": {\n    "node": ">=18 <27",\n    "npm": ">=9"\n  }\n}\n'


def test_node_pin_is_engines_node() -> None:
    assert node_pin(PACKAGE) == ">=18 <27"


@pytest.mark.parametrize("text", ['{"name": "toy"}', '{"engines": {"npm": ">=9"}}', "[]"])
def test_a_package_without_engines_node_has_no_pin(text: str) -> None:
    assert node_pin(text) is None


@pytest.mark.parametrize("text", ["{", '{"engines": {"node": 20}}'])
def test_an_unreadable_package_json_is_unreadable(text: str) -> None:
    with pytest.raises(UnreadablePinError):
        node_pin(text)


@pytest.mark.parametrize(
    ("range_", "ok"),
    [
        (">=18", True),
        (">=18 <27", True),
        (">=18.0.0 <26.0.0", False),
        (">= 20", True),
        ("26", True),
        ("26.x", True),
        ("26.1.0", False),
        ("26.14.0", True),
        (">=26.15", False),
        (">=26.14", True),
        ("*", True),
        ("", True),
        ("20", False),
        ("^20.0.0", False),
        ("^26.0.0", True),
        ("^25.1.0", False),
        ("~26.14", True),
        ("~26.2", False),
        ("~25.9.0", False),
        ("^20 || ^22 || ^26", True),
        ("^18 || ^20", False),
        ("18 - 22", False),
        ("20 - 26", True),
        (">22", True),
        (">26", False),
        (">=27", False),
        ("<26", False),
        ("<=26", True),
        ("<=26.13", False),
        ("<=25.9.9", False),
        ("v26.0.0", False),
        ("v26.14.0", True),
        (">=18 <20 || >=24", True),
    ],
)
def test_node_admits_a_range_that_includes_the_sandbox_node(range_: str, ok: bool) -> None:
    assert node_admits(range_, "26.14.0") is ok


def test_a_node_range_that_is_no_range_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        node_admits("lts/*", "26.14.0")


PYPROJECT = (
    '[project]\nname = "toy"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n'
    '\n[build-system]\nrequires = ["hatchling"]\n'
)


def test_python_pin_is_requires_python() -> None:
    assert python_pin(PYPROJECT) == ">=3.10,<3.14"


@pytest.mark.parametrize(
    "text", ['[project]\nname = "toy"\n', "[tool.black]\nline-length = 100\n", ""]
)
def test_a_pyproject_without_requires_python_has_no_pin(text: str) -> None:
    assert python_pin(text) is None


def test_an_unparseable_pyproject_is_unreadable() -> None:
    with pytest.raises(UnreadablePinError):
        python_pin("[project\n")


@pytest.mark.parametrize(
    ("spec", "ok"),
    [
        (">=3.10", True),
        (">=3.12", True),
        (">=3.13", False),
        (">=3.10,<3.14", True),
        (">=3.10, <3.12", False),
        ("<3.13", True),
        ("<4", True),
        ("==3.12.*", True),
        ("==3.11.*", False),
        ("!=3.12.*", False),
        ("!=3.11.*", True),
        ("~=3.10", True),
        ("~=3.13", False),
        ("~=3.11.0", False),
        (">=3.9,!=3.12.*", False),
    ],
)
def test_python_decides_a_specifier_that_holds_for_every_3_12_patch(spec: str, ok: bool) -> None:
    assert python_admits(spec, "3.12") is ok


@pytest.mark.parametrize(
    "spec", [">3.12", ">=3.12.1", "~=3.12.1", "<=3.12", "<3.12.5", "==3.12", "==3.12.0"]
)
def test_python_does_not_decide_a_specifier_that_depends_on_the_patch(spec: str) -> None:
    with pytest.raises(IndeterminatePinError):
        python_admits(spec, "3.12")


@pytest.mark.parametrize("spec", ["3.12", ">=latest", "~=3", ">=3.12.*", "===3.12"])
def test_a_python_specifier_that_is_no_specifier_is_unreadable(spec: str) -> None:
    with pytest.raises(UnreadablePinError):
        python_admits(spec, "3.12")
