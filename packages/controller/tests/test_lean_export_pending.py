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
        {"ie": 5, "letE": {"name": 0, "type": 0, "value": 2, "body": 0, "nondep": False}},
        {"ie": 6, "letE": {"name": 0, "type": 0, "value": 0, "body": 2, "nondep": False}},
        {"ie": 7, "forallE": {"name": 0, "type": 2, "body": 0, "binderInfo": "default"}},
        {"ie": 8, "forallE": {"name": 0, "type": 0, "body": 2, "binderInfo": "default"}},
        {"ie": 9, "proj": {"typeName": 2, "idx": 0, "struct": 2}},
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


@pytest.mark.parametrize(
    "value", [5, 6, 7, 8, 9], ids=["let-value", "let-body", "pi-type", "pi-body", "proj"]
)
def test_a_sorry_under_let_forall_or_proj_makes_a_theorem_pending(value: int) -> None:
    reference = export(p_value=value)
    assert verdict(export(p_value=PROP), reference)["declarations"] == "ok"
    assert verdict(export(p_value=PROP, q_value=PROP), reference)["declarations"] == "changed"


A, D, T, EVIL = 2, 3, 4, 5


def chain(
    a_value: int = SORRY,
    a_type: int = PROP,
    d_value: int = 3,
    sorry: bool = True,
    evil: bool = False,
) -> list[bytes]:
    """A theorem a, a definition d whose value names a, and the target t whose statement names d.
    Expressions: 0 Prop, 1 Type, 2 sorryAx, 3 a, 4 d, 5 an axiom of the candidate's."""
    records: list[dict[str, Any]] = [
        META,
        {"in": 1, "str": {"pre": 0, "str": "sorryAx"}},
        {"in": 2, "str": {"pre": 0, "str": "a"}},
        {"in": 3, "str": {"pre": 0, "str": "d"}},
        {"in": 4, "str": {"pre": 0, "str": "t"}},
        {"in": 5, "str": {"pre": 0, "str": "evil"}},
        {"il": 1, "succ": 0},
        {"ie": 0, "sort": 0},
        {"ie": 1, "sort": 1},
        {"ie": 2, "const": {"name": 1, "us": []}},
        {"ie": 3, "const": {"name": A, "us": []}},
        {"ie": 4, "const": {"name": D, "us": []}},
        {"ie": 5, "const": {"name": EVIL, "us": []}},
    ]
    axiom = {"levelParams": [], "type": PROP, "isUnsafe": False}
    if sorry:
        records.append({"axiom": axiom | {"name": 1}})
    if evil:
        records.append({"axiom": axiom | {"name": EVIL}})
    records += [
        {"thm": {"name": A, "levelParams": [], "type": a_type, "value": a_value, "all": [A]}},
        {
            "def": {
                "name": D,
                "levelParams": [],
                "type": PROP,
                "value": d_value,
                "hints": "opaque",
                "safety": "safe",
                "all": [D],
            }
        },
        {"thm": {"name": T, "levelParams": [], "type": 4, "value": TYPE, "all": [T]}},
    ]
    return [json.dumps(record).encode() + b"\n" for record in records]


def judged(candidate: list[bytes], allowed: list[str] | None = None) -> dict[str, str]:
    shared = exportmodel.Interner()
    trusted = exportreader.parse(chain(), shared)
    found = exportreader.parse(candidate, shared)
    target = [exportmodel.intern_name(shared, ["t"])]
    return exportcompare.compare(trusted, found, target, allowed or [])


def test_the_statement_closure_does_not_follow_the_proof_of_a_pending_theorem() -> None:
    honest = chain(a_value=TYPE, sorry=False)
    assert judged(honest) == {"kind": "ok", "statement": "ok", "declarations": "ok", "axioms": "ok"}


def test_the_statement_of_a_pending_theorem_in_the_closure_still_counts() -> None:
    assert judged(chain(a_value=TYPE, a_type=TYPE, sorry=False))["declarations"] == "changed"


def test_a_definition_in_the_closure_that_names_a_pending_theorem_keeps_its_value() -> None:
    assert judged(chain(a_value=TYPE, d_value=TYPE, sorry=False))["declarations"] == "changed"


def test_a_theorem_the_closure_reaches_that_is_not_pending_keeps_its_proof() -> None:
    shared = exportmodel.Interner()
    trusted = exportreader.parse(chain(a_value=TYPE, sorry=False), shared)
    found = exportreader.parse(chain(a_value=PROP, sorry=False), shared)
    target = [exportmodel.intern_name(shared, ["t"])]
    assert exportcompare.compare(trusted, found, target, [])["declarations"] == "changed"


def test_a_pending_theorem_proved_with_an_axiom_outside_the_allowed_three_is_refused() -> None:
    found = judged(chain(a_value=EVIL, sorry=False, evil=True), ["propext"])
    assert found["axioms"] == "other"


def test_the_proof_term_of_a_pending_theorem_is_walked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    walked: list[int] = []
    real = exportcompare._pending

    def counting(reference: Any, entry: Any) -> bool:
        walked.append(1)
        return real(reference, entry)

    monkeypatch.setattr(exportcompare, "_pending", counting)
    judged(chain(a_value=TYPE, sorry=False))
    assert len(walked) == 1
