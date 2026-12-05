"""A theorem the trusted side proves by sorry may be proved any way in the candidate; nothing
else the trusted side has may change, a definition's value included."""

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
PROP, TYPE, SORRY, APP = 0, 1, 2, 3


def export(
    p_value: int = SORRY,
    q_value: int = TYPE,
    p_type: int = PROP,
    p_kind: str = "thm",
    d_value: int = PROP,
) -> list[bytes]:
    """Constants p (a theorem), q (a theorem), d (a definition) and the sorry axiom. The
    expressions are 0 Prop, 1 Type, 2 sorryAx, 3 sorryAx applied to Prop, 4 a lambda over
    sorryAx; nothing here is typed, since the reader only reads structure."""
    p = {"name": 1, "levelParams": [], "type": p_type, "value": p_value, "all": [1]}
    d = {
        "name": 3,
        "levelParams": [],
        "type": PROP,
        "value": d_value,
        "hints": "opaque",
        "safety": "safe",
        "all": [3],
    }
    records: list[dict[str, Any]] = [
        META,
        {"in": 1, "str": {"pre": 0, "str": "p"}},
        {"in": 2, "str": {"pre": 0, "str": "sorryAx"}},
        {"in": 3, "str": {"pre": 0, "str": "d"}},
        {"in": 4, "str": {"pre": 0, "str": "q"}},
        {"il": 1, "succ": 0},
        {"ie": 0, "sort": 0},
        {"ie": 1, "sort": 1},
        {"ie": 2, "const": {"name": 2, "us": []}},
        {"ie": 3, "app": {"fn": 2, "arg": 0}},
        {
            "ie": 4,
            "lam": {"name": 0, "type": 0, "body": 3, "binderInfo": "default"},
        },
        {"axiom": {"name": 2, "levelParams": [], "type": PROP, "isUnsafe": False}},
        {"def": d},
        {p_kind: p if p_kind == "thm" else p | {"hints": "opaque", "safety": "safe"}},
        {"thm": {"name": 4, "levelParams": [], "type": PROP, "value": q_value, "all": [4]}},
    ]
    return [json.dumps(record).encode() + b"\n" for record in records]


def verdict(candidate: list[bytes], reference: list[bytes] | None = None) -> dict[str, str]:
    shared = exportmodel.Interner()
    trusted = exportreader.parse(reference or export(), shared)
    found = exportreader.parse(candidate, shared)
    return exportcompare.compare(trusted, found, [], [])


def test_the_same_export_is_the_same() -> None:
    assert verdict(export())["declarations"] == "ok"


@pytest.mark.parametrize("value", [PROP, TYPE, APP, 4])
def test_a_theorem_proved_by_sorry_may_have_any_proof(value: int) -> None:
    assert verdict(export(p_value=value))["declarations"] == "ok"


def test_a_sorry_nested_in_the_proof_term_still_makes_it_pending() -> None:
    reference = export(p_value=4)
    assert verdict(export(p_value=PROP), reference)["declarations"] == "ok"


def test_a_theorem_proved_without_sorry_must_keep_its_proof() -> None:
    assert verdict(export(q_value=PROP))["declarations"] == "changed"


def test_a_pending_theorem_must_keep_its_statement() -> None:
    assert verdict(export(p_type=TYPE))["declarations"] == "changed"


def test_a_pending_theorem_cannot_become_a_definition() -> None:
    assert verdict(export(p_kind="def"))["declarations"] == "changed"


def test_a_definition_must_keep_its_value_whatever_its_type() -> None:
    assert verdict(export(d_value=TYPE))["declarations"] == "changed"


def test_a_pending_theorem_proved_by_sorry_again_is_refused_on_the_axioms() -> None:
    assert verdict(export(p_value=APP))["axioms"] == "sorryAx"
