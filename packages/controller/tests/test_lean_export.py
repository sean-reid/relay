"""The comparison of lean4export text, on a real export and on edits of it."""

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

SOURCE = Path(__file__).parents[3] / "images" / "lean" / "relay-lean" / "exportcheck.py"
_spec = importlib.util.spec_from_file_location("exportcheck", SOURCE)
assert _spec is not None
assert _spec.loader is not None
ec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec)

REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"
TARGET = "Nat.add_comm"
Records = list[dict[str, Any]]


def load() -> Records:
    return [json.loads(line) for line in REAL.read_text().splitlines()]


def lines(records: Records) -> list[bytes]:
    return [json.dumps(item).encode() + b"\n" for item in records]


def parse(records: Records, interner: Any = None, max_bytes: int = 1 << 30) -> Any:
    return ec.parse(lines(records), interner or ec.Interner(), max_bytes)


def names(records: Records) -> dict[str, int]:
    """Each name's text and its index, rebuilt the plain way."""
    found: dict[int, str] = {0: ""}
    for item in records:
        if "in" in item:
            body = item.get("str") or item["num"]
            part = body["str"] if "str" in item else str(body["i"])
            before = found[body["pre"]]
            found[item["in"]] = f"{before}.{part}" if before else part
    return {text: index for index, text in found.items()}


def decl(records: Records, text: str) -> dict[str, Any]:
    index = names(records)[text]
    for item in records:
        for kind in ("def", "thm", "axiom", "opaque", "quot"):
            if kind in item and item[kind]["name"] == index:
                return item[kind]  # type: ignore[no-any-return]
        if "inductive" in item and any(t["name"] == index for t in item["inductive"]["types"]):
            return item["inductive"]  # type: ignore[no-any-return]
    raise KeyError(text)


def verdict(candidate: Records, allowed: list[str] | None = None) -> dict[str, str]:
    shared = ec.Interner()
    reference = parse(load(), shared)
    return ec.compare(reference, parse(candidate, shared), [TARGET], allowed or [])  # type: ignore[no-any-return]


def test_an_export_compared_with_itself_is_the_same_everywhere() -> None:
    assert verdict(load()) == {
        "kind": "ok",
        "statement": "ok",
        "declarations": "ok",
        "axioms": "ok",
    }


def test_an_export_numbered_differently_and_holding_more_compares_equal() -> None:
    other = REAL.with_name("add_comm_with_more.ndjson")
    shared = ec.Interner()
    reference = parse(load(), shared)
    candidate = ec.read(str(other), shared)
    assert len(candidate.consts) > len(reference.consts)
    assert ec.compare(reference, candidate, [TARGET], []) == {
        "kind": "ok",
        "statement": "ok",
        "declarations": "ok",
        "axioms": "ok",
    }


def test_a_theorem_whose_type_differs_is_a_changed_statement() -> None:
    edited = load()
    names_ = names(edited)
    for item in edited:
        if "const" in item and item["const"]["name"] == names_["HAdd.hAdd"]:
            item["const"]["name"] = names_["HAdd.mk"]
    assert verdict(edited)["statement"] == "changed"


def test_a_theorem_with_other_level_parameters_is_a_changed_statement() -> None:
    edited = load()
    other = names(edited)["Nat"]
    decl(edited, TARGET)["levelParams"] = [other]
    assert verdict(edited)["statement"] == "changed"


def test_a_definition_in_place_of_the_theorem_is_not_a_theorem() -> None:
    edited = load()
    body = decl(edited, TARGET)
    for item in edited:
        if item.get("thm") is body:
            item["def"] = {**body, "hints": "opaque", "safety": "safe"}
            del item["thm"]
    assert verdict(edited)["kind"] == "not_a_theorem"


def test_a_missing_theorem_is_not_a_theorem() -> None:
    index = names(load())[TARGET]
    edited = [i for i in load() if not ("thm" in i and i["thm"]["name"] == index)]
    assert verdict(edited)["kind"] == "not_a_theorem"


def test_a_different_value_in_the_statements_closure_is_a_changed_declaration() -> None:
    edited = load()
    body = decl(edited, "instHAdd")
    body["value"] = 0
    assert verdict(edited)["declarations"] == "changed"


def test_a_constant_the_statement_needs_but_the_export_lacks_is_a_changed_declaration() -> None:
    edited = load()
    gone = names(edited)["instHAdd"]
    edited = [item for item in edited if not ("def" in item and item["def"]["name"] == gone)]
    assert verdict(edited)["declarations"] == "changed"


def test_a_redefined_inductive_type_is_a_changed_declaration() -> None:
    edited = load()
    decl(edited, "Nat")["types"][0]["numParams"] = 1
    assert verdict(edited)["declarations"] == "changed"


def add_axiom(records: Records, text: str) -> Records:
    edited = copy.deepcopy(records)
    count = len([i for i in edited if "in" in i]) + 1
    edited.append({"in": count, "str": {"pre": 0, "str": text}})
    edited.append({"axiom": {"name": count, "levelParams": [], "type": 0, "isUnsafe": False}})
    return edited


@pytest.mark.parametrize(
    ("axiom", "shown"),
    [
        ("sorryAx", "sorryAx"),
        ("myOwnAxiom", "other"),
    ],
)
def test_an_axiom_outside_the_allowed_list_is_named_from_a_fixed_vocabulary(
    axiom: str, shown: str
) -> None:
    assert verdict(add_axiom(load(), axiom))["axioms"] == shown


def test_an_allowed_axiom_is_fine() -> None:
    assert verdict(add_axiom(load(), "propext"), ["propext"])["axioms"] == "ok"


def test_an_unused_extra_declaration_changes_nothing_about_the_statement() -> None:
    result = verdict(add_axiom(load(), "propext"), ["propext"])
    assert (result["kind"], result["statement"], result["declarations"]) == ("ok",) * 3


def test_a_reference_missing_its_target_raises_instead_of_failing_the_candidate() -> None:
    shared = ec.Interner()
    reference = parse(load(), shared)
    with pytest.raises(ec.ExportError, match="no theorem Nope"):
        ec.compare(reference, parse(load(), shared), ["Nope"], [])


def test_a_reference_target_that_is_not_a_theorem_is_an_error() -> None:
    shared = ec.Interner()
    reference = parse(load(), shared)
    with pytest.raises(ec.ExportError, match="no theorem Nat"):
        ec.compare(reference, parse(load(), shared), ["Nat"], [])


def broken(change: Any) -> Records:
    edited = load()
    change(edited)
    return edited


@pytest.mark.parametrize(
    "edit",
    [
        lambda r: r[1].update({"in": 5}),
        lambda r: r.append({"ie": 99999, "app": {"fn": 0, "arg": 0}}),
        lambda r: r.append(
            {"ie": len([i for i in r if "ie" in i]), "app": {"fn": 99999, "arg": 0}}
        ),
        lambda r: r.append({"surprise": {}}),
        lambda r: r.append({"in": len([i for i in r if "in" in i]), "other": {}}),
        lambda r: r.append({"il": len([i for i in r if "il" in i]) + 2, "succ": 0}),
        lambda r: r.append({"ie": len([i for i in r if "ie" in i]), "natVal": "12x"}),
        lambda r: r.append({"ie": len([i for i in r if "ie" in i]), "bvar": -1}),
        lambda r: r.append({"ie": len([i for i in r if "ie" in i]), "mdata": {}}),
        lambda r: r[0]["meta"]["format"].update({"version": "2.0.0"}),
        lambda r: r.append(r[-1]),
        lambda r: r.append({"axiom": {"name": 0}}),
    ],
)
def test_malformed_text_is_refused(edit: Any) -> None:
    with pytest.raises(ec.ExportError):
        parse(broken(edit))


@pytest.mark.parametrize(
    "raw",
    [
        [b""],
        [b"not json\n"],
        [b"[]\n"],
        [b'{"meta": {"format": {"version": "3.1.0"}}}\n', b"{{{\n"],
        [b'{"meta": {"format": {"version": "3.1.0"}}}\n', b"[" * 100000 + b"\n"],
        [b'{"meta": 1}\n'],
    ],
)
def test_text_that_is_not_an_export_is_refused(raw: list[bytes]) -> None:
    with pytest.raises(ec.ExportError):
        ec.parse(raw, ec.Interner())


def test_an_export_over_the_size_limit_is_refused() -> None:
    with pytest.raises(ec.TooLargeError):
        parse(load(), max_bytes=1000)


def test_a_line_over_the_line_limit_is_refused() -> None:
    huge = [
        b'{"meta": {"format": {"version": "3.1.0"}}}\n',
        b'{"in": 1, "str": {"pre": 0, "str": "' + b"a" * (5 << 20) + b'"}}\n',
    ]
    with pytest.raises(ec.TooLargeError):
        ec.parse(huge, ec.Interner())


def test_a_name_with_more_parts_than_the_limit_is_refused() -> None:
    records = load()[:1]
    for index in range(1, ec.MAX_NAME_PARTS + 3):
        records.append({"in": index, "str": {"pre": index - 1, "str": "x"}})
    with pytest.raises(ec.ExportError, match="too many parts"):
        parse(records)


def test_two_names_that_print_alike_stay_two_names() -> None:
    records = load()[:1]
    records.append({"in": 1, "str": {"pre": 0, "str": "1"}})
    records.append({"in": 2, "num": {"pre": 0, "i": 1}})
    export = parse(records)
    assert export.names[1] != export.names[2]
    assert export.text[export.names[1]] == export.text[export.names[2]] == "1"
