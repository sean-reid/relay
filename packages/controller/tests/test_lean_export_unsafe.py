"""No target may use an unsafe or partial constant, the trusted side's own included."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

IMAGE = Path(__file__).parents[3] / "images" / "lean" / "relay-lean"
sys.dont_write_bytecode = True
sys.path.insert(0, str(IMAGE))
import exportcompare  # noqa: E402
import exportmodel  # noqa: E402
import exportreader  # noqa: E402

META = {
    "meta": {
        "exporter": {"name": "x", "version": "1"},
        "format": {"version": "3.1.0"},
        "lean": {"githash": "a", "version": "4"},
    }
}
PROP, USE_U, USE_H = 0, 1, 2
P, U, H = 1, 2, 3
KINDS = ["unsafe", "partial", "unsafe-opaque"]


def export(proof: int, kind: str = "unsafe", safe_helper: bool = False) -> list[bytes]:
    """A target theorem p, an unsafe or partial constant u, and a helper h that uses u. The
    expressions are 0 Prop, 1 u, 2 h; nothing here is typed, the reader only reads structure."""
    body = {"name": U, "levelParams": [], "type": PROP, "value": PROP, "all": [U]}
    if kind == "unsafe-opaque":
        u = {"opaque": body | {"isUnsafe": True}}
    else:
        u = {"def": body | {"hints": "abbrev", "safety": kind}}
    helper = {
        "name": H,
        "levelParams": [],
        "type": PROP,
        "value": USE_U,
        "hints": "abbrev",
        "safety": "safe" if safe_helper else kind.removesuffix("-opaque"),
        "all": [H],
    }
    records: list[dict[str, Any]] = [
        META,
        {"in": 1, "str": {"pre": 0, "str": "p"}},
        {"in": 2, "str": {"pre": 0, "str": "u"}},
        {"in": 3, "str": {"pre": 0, "str": "h"}},
        {"ie": 0, "sort": 0},
        {"ie": 1, "const": {"name": U, "us": []}},
        {"ie": 2, "const": {"name": H, "us": []}},
        u,
        {"def": helper},
        {"thm": {"name": P, "levelParams": [], "type": PROP, "value": proof, "all": [P]}},
    ]
    return [json.dumps(record).encode() + b"\n" for record in records]


def declarations(proof: int, kind: str = "unsafe", safe_helper: bool = False) -> str:
    shared = exportmodel.Interner()
    trusted = exportreader.parse(export(PROP, kind, safe_helper), shared)
    candidate = exportreader.parse(export(proof, kind, safe_helper), shared)
    target = [exportmodel.intern_name(shared, ["p"])]
    return exportcompare.compare(trusted, candidate, target, [])["declarations"]


@pytest.mark.parametrize("kind", KINDS)
def test_an_identical_unsafe_constant_used_directly_is_refused(kind: str) -> None:
    assert declarations(USE_U, kind) == "changed"


@pytest.mark.parametrize("kind", KINDS)
def test_an_identical_unsafe_constant_used_through_a_helper_is_refused(kind: str) -> None:
    assert declarations(USE_H, kind) == "changed"


@pytest.mark.parametrize("kind", KINDS)
def test_an_identical_unsafe_constant_that_no_target_uses_is_left_alone(kind: str) -> None:
    assert declarations(PROP, kind) == "ok"


def test_a_safe_helper_over_an_unsafe_constant_still_reaches_it() -> None:
    assert declarations(USE_H, "unsafe", safe_helper=True) == "changed"


def test_a_proof_using_only_safe_constants_is_fine() -> None:
    assert declarations(USE_H, "safe") == "ok"
