"""The strict reading and the comparison of lean4export text, on a real export and edits of it."""

import copy
import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from lean_forge import Forge

SOURCE = Path(__file__).parents[3] / "images" / "lean" / "relay-lean" / "exportcheck.py"
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("exportcheck", SOURCE)
assert _spec is not None
assert _spec.loader is not None
ec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec)

REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"
TARGET = "Nat.add_comm"
Records = list[dict[str, Any]]
OK = {"kind": "ok", "statement": "ok", "declarations": "ok", "axioms": "ok"}


def load() -> Records:
    return [json.loads(line) for line in REAL.read_text().splitlines()]


def lines(records: Records) -> list[bytes]:
    return [json.dumps(item).encode() + b"\n" for item in records]


def parse(records: Records, interner: Any = None, max_bytes: int = 1 << 30) -> Any:
    return ec.parse(lines(records), interner or ec.Interner(), max_bytes)


def target(interner: Any) -> list[int]:
    return [ec.intern_name(interner, TARGET.split("."))]


def names(records: Records) -> dict[str, int]:
    return {
        ".".join(map(str, parts)): index for index, parts in Forge(records).name_parts().items()
    }


def decl(records: Records, text: str) -> dict[str, Any]:
    index = names(records)[text]
    for item in records:
        for kind in ("def", "thm", "axiom", "opaque", "quot"):
            if kind in item and item[kind]["name"] == index:
                return item[kind]  # type: ignore[no-any-return]
        if "inductive" in item and any(t["name"] == index for t in item["inductive"]["types"]):
            return item["inductive"]  # type: ignore[no-any-return]
    raise KeyError(text)


def verdict(
    candidate: Records, allowed: list[str] | None = None, reference: Records | None = None
) -> dict[str, str]:
    shared = ec.Interner()
    trusted = parse(reference or load(), shared)
    return ec.compare(trusted, parse(candidate, shared), target(shared), allowed or [])  # type: ignore[no-any-return]


def test_an_export_compared_with_itself_is_the_same_everywhere() -> None:
    assert verdict(load()) == OK


def test_an_export_numbered_differently_and_holding_more_compares_equal() -> None:
    other = REAL.with_name("add_comm_with_more.ndjson")
    shared = ec.Interner()
    reference = parse(load(), shared)
    candidate = ec.read(str(other), shared)
    assert len(candidate.consts) > len(reference.consts)
    assert ec.compare(reference, candidate, target(shared), []) == OK


def test_a_theorem_whose_type_differs_is_a_changed_statement() -> None:
    edited = load()
    names_ = names(edited)
    for item in edited:
        if "const" in item and item["const"]["name"] == names_["HAdd.hAdd"]:
            item["const"]["name"] = names_["HAdd.mk"]
    assert verdict(edited)["statement"] == "changed"


def test_a_theorem_with_other_level_parameters_is_a_changed_statement() -> None:
    edited = load()
    decl(edited, TARGET)["levelParams"] = [names(edited)["Nat"]]
    assert verdict(edited)["statement"] == "changed"


def test_a_theorem_with_another_proof_is_still_the_same_statement() -> None:
    edited = load()
    decl(edited, TARGET)["value"] = decl(edited, "instHAdd")["value"]
    assert verdict(edited)["statement"] == "ok"


def test_a_definition_in_place_of_the_theorem_is_not_a_theorem() -> None:
    edited = load()
    body = decl(edited, TARGET)
    for item in edited:
        if item.get("thm") is body:
            item["def"] = {**body, "hints": "opaque", "safety": "safe"}
            del item["thm"]
    assert verdict(edited)["kind"] == "not_a_theorem"


def test_an_axiom_in_place_of_the_theorem_is_not_a_theorem() -> None:
    forge = Forge(load())
    index = forge.name(TARGET)
    body = forge.remove("thm", index)
    forge.append(
        "axiom", {"name": index, "levelParams": [], "type": body["type"], "isUnsafe": False}
    )
    assert verdict(forge.records, [TARGET])["kind"] == "not_a_theorem"


def test_a_missing_theorem_is_not_a_theorem() -> None:
    index = names(load())[TARGET]
    edited = [i for i in load() if not ("thm" in i and i["thm"]["name"] == index)]
    assert verdict(edited)["kind"] == "not_a_theorem"


def test_a_different_value_in_the_statements_closure_is_a_changed_declaration() -> None:
    edited = load()
    decl(edited, "instHAdd")["value"] = 0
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


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [
        ("outParam", "hints", "opaque"),
        ("outParam", "safety", "partial"),
        ("outParam", "all", []),
        ("outParam", "levelParams", []),
        ("Add.add", "type", 0),
    ],
)
def test_any_changed_detail_of_a_constant_the_reference_has_is_a_changed_declaration(
    name: str, field: str, value: Any
) -> None:
    edited = load()
    decl(edited, name)[field] = value
    assert verdict(edited)["declarations"] == "changed"


def test_a_constant_the_reference_has_but_the_statement_does_not_need_is_still_compared() -> None:
    reference = load()
    edited = load()
    decl(edited, "Nat.brecOn")["value"] = 0
    assert verdict(edited, reference=reference)["declarations"] == "changed"


def test_a_constructor_or_recursor_that_differs_is_a_changed_declaration() -> None:
    for piece in ("ctors", "recs"):
        edited = load()
        decl(edited, "Eq")[piece][0]["numParams"] += 1
        assert verdict(edited)["declarations"] == "changed"


def with_axiom(records: Records, text: str, forged: bool = False) -> Records:
    forge = Forge(records)
    if forged:
        forge.lies(text)
    else:
        name = forge.name(text)
        forge.append("axiom", {"name": name, "levelParams": [], "type": 0, "isUnsafe": False})
    return forge.records


@pytest.mark.parametrize(
    ("axiom", "shown"),
    [("sorryAx", "other"), ("myOwnAxiom", "other")],
)
def test_an_axiom_the_reference_lacks_is_other_even_when_its_name_is_allowed(
    axiom: str, shown: str
) -> None:
    candidate = with_axiom(load(), axiom, forged=True)
    assert verdict(candidate, [axiom])["axioms"] == shown
    assert verdict(candidate, [axiom])["declarations"] == "changed"


def test_an_axiom_the_reference_has_is_named_when_it_is_not_allowed() -> None:
    reference = with_axiom(load(), "sorryAx", forged=True)
    assert verdict(reference, reference=reference)["axioms"] == "sorryAx"
    assert verdict(reference, ["sorryAx"], reference=reference)["axioms"] == "ok"


def test_an_allowed_axiom_with_another_type_than_the_reference_is_other() -> None:
    reference = with_axiom(load(), "propext", forged=True)
    candidate = with_axiom(load(), "propext")
    found = verdict(candidate, ["propext"], reference=reference)
    assert found["axioms"] == "other"
    assert found["declarations"] == "changed"


def test_an_axiom_named_like_a_standard_one_but_made_of_one_part_is_other() -> None:
    reference = with_axiom(load(), "Classical.choice", forged=True)
    forge = Forge(load())
    one = {"in": len(forge.name_parts()), "str": {"pre": 0, "str": "Classical.choice"}}
    forge.records.append(one)
    forge.append(
        "axiom",
        {"name": one["in"], "levelParams": [], "type": forge.prop_forall(), "isUnsafe": False},
    )
    found = verdict(forge.records, ["Classical.choice"], reference=reference)
    assert found["axioms"] == "other"


def test_a_new_quotient_declaration_is_a_changed_declaration() -> None:
    forge = Forge(load())
    name = forge.name("MyQuot")
    forge.append("quot", {"name": name, "levelParams": [], "type": 0, "kind": "type"})
    assert verdict(forge.records)["declarations"] == "changed"


@pytest.mark.parametrize("kind", ["def", "thm", "opaque"])
def test_a_new_definition_theorem_or_opaque_constant_is_fine(kind: str) -> None:
    forge = Forge(load())
    name = forge.name("MyOwn")
    body: dict[str, Any] = {"name": name, "levelParams": [], "type": 0, "all": [name]}
    if kind != "thm":
        body["value"] = 0
    if kind == "def":
        body |= {"hints": "abbrev", "safety": "safe"}
    if kind == "opaque":
        body["isUnsafe"] = False
    if kind == "thm":
        body["value"] = 0
    forge.append(kind, body)
    assert verdict(forge.records) == OK


def test_a_candidate_with_a_theorem_the_reference_has_but_another_value_is_changed() -> None:
    edited = load()
    names_ = names(edited)
    assert names_["Nat.add_comm._f"]
    inner = decl(edited, "Nat.add_comm._f")
    inner["value"] = inner["type"]
    assert verdict(edited)["declarations"] == "changed"


def test_a_reference_missing_its_target_raises_a_reference_problem() -> None:
    shared = ec.Interner()
    reference = parse(load(), shared)
    nowhere = [ec.intern_name(shared, ["Nope"])]
    with pytest.raises(ec.ReferenceProblem):
        ec.compare(reference, parse(load(), shared), nowhere, [])
    with pytest.raises(ec.ReferenceProblem):
        ec.check_targets(reference, nowhere)


def test_a_reference_target_that_is_not_a_theorem_is_a_reference_problem() -> None:
    shared = ec.Interner()
    reference = parse(load(), shared)
    with pytest.raises(ec.ReferenceProblem):
        ec.compare(reference, parse(load(), shared), [ec.intern_name(shared, ["Nat"])], [])


def broken(change: Any) -> Records:
    edited = load()
    change(edited)
    return edited


def count(records: Records, key: str) -> int:
    return len([i for i in records if key in i])


@pytest.mark.parametrize(
    "edit",
    [
        lambda r: r[1].update({"in": 5}),
        lambda r: r.append({"ie": 99999, "app": {"fn": 0, "arg": 0}}),
        lambda r: r.append({"ie": count(r, "ie"), "app": {"fn": 99999, "arg": 0}}),
        lambda r: r.append({"surprise": {}}),
        lambda r: r.append({"in": count(r, "in") + 1, "other": {}}),
        lambda r: r.append({"il": count(r, "il") + 2, "succ": 0}),
        lambda r: r.append({"ie": count(r, "ie"), "natVal": "12x"}),
        lambda r: r.append({"ie": count(r, "ie"), "natVal": "007"}),
        lambda r: r.append({"ie": count(r, "ie"), "natVal": "٣"}),
        lambda r: r.append({"ie": count(r, "ie"), "bvar": -1}),
        lambda r: r.append({"ie": count(r, "ie"), "mdata": {}}),
        lambda r: r[0]["meta"]["format"].update({"version": "2.0.0"}),
        lambda r: r[0]["meta"].update({"extra": 1}),
        lambda r: r.append(r[-1]),
        lambda r: r.append({"axiom": {"name": 0}}),
        lambda r: r.append({"in": count(r, "in") + 1, "il": 1, "str": {"pre": 0, "str": "x"}}),
        lambda r: r.append({"ie": count(r, "ie"), "bvar": 0, "sort": 0}),
        lambda r: r.append({"ie": count(r, "ie"), "bvar": 0, "extra": 1}),
        lambda r: r.append({"in": count(r, "in") + 1, "str": {"pre": 0, "str": "x", "i": 1}}),
        lambda r: r.append({"in": count(r, "in") + 1, "str": {"pre": 0, "str": "\ud800"}}),
        lambda r: r.append({"ie": count(r, "ie"), "const": {"name": 0, "us": [], "extra": 1}}),
        lambda r: r.append({"ie": count(r, "ie"), "lam": {"name": 0, "type": 0, "body": 0}}),
        lambda r: r.append(
            {
                "ie": count(r, "ie"),
                "lam": {"name": 0, "type": 0, "body": 0, "binderInfo": "weird"},
            }
        ),
        lambda r: r.append({"in": 1, "str": {"pre": 0, "str": "Nat"}}),
        lambda r: r.append({"ie": 0, "sort": 0}),
        lambda r: r.append({"il": count(r, "il"), "succ": 0}),
        lambda r: (
            r.append({"ie": count(r, "ie"), "sort": 0})
            or r.append({"ie": count(r, "ie"), "sort": 0})
        ),
    ],
)
def test_malformed_text_is_refused(edit: Any) -> None:
    with pytest.raises(ec.ExportError):
        parse(broken(edit))


def test_a_name_declared_twice_under_different_numbers_is_refused() -> None:
    records = load()
    nat = names(records)["Nat"]
    again = {"in": count(records, "in") + 1, "str": {"pre": 0, "str": "Nat"}}
    assert nat
    with pytest.raises(ec.ExportError, match="declared twice"):
        parse([*records, again])


META = b'{"meta":{"exporter":{"name":"x","version":"1"},"format":{"version":"3.1.0"},"lean":{"githash":"a","version":"4"}}}\n'


@pytest.mark.parametrize(
    "line",
    [
        b'{"in":1,"in":2,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":1,"str":{"pre":0,"pre":0,"str":"a"}}\n',
        b'{"in":1,"str":{"pre":0,"str":"a"}} {"in":2}\n',
        b'{"in":1.0,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":1e0,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":NaN,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":Infinity,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":-Infinity,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":01,"str":{"pre":0,"str":"a"}}\n',
        b'{"in":1,"str":{"pre":0,"str":"\xff"}}\n',
        b'{"in":1,"str":{"pre":0,"str":"a"}}\x00\n',
        b'\xef\xbb\xbf{"in":1,"str":{"pre":0,"str":"a"}}\n',
        b'["in"]\n',
        b"null\n",
    ],
)
def test_text_the_reader_and_the_checker_might_read_differently_is_refused(line: bytes) -> None:
    with pytest.raises(ec.ExportError):
        ec.parse([META, line], ec.Interner())


def test_whitespace_and_key_order_do_not_matter_and_are_normalised() -> None:
    shaken = META + b' { "str" : {"str":"a","pre":0} ,\t"in":1 } \r\n'
    out = io.BytesIO()
    ec.parse(shaken.splitlines(keepends=True), ec.Interner(), canonical=out)
    assert out.getvalue().splitlines()[1] == b'{"in":1,"str":{"pre":0,"str":"a"}}'


def test_the_canonical_copy_reads_back_to_the_same_export() -> None:
    first = ec.Interner()
    out = io.BytesIO()
    original = ec.parse(lines(load()), first, canonical=out)
    again = ec.parse(out.getvalue().splitlines(keepends=True), first)
    assert original.consts == again.consts
    assert len(out.getvalue().splitlines()) == len(load())


def test_the_canonical_copy_of_text_with_other_unicode_is_plain_ascii() -> None:
    records = [*load(), {"in": 99, "str": {"pre": 0, "str": "naïve ∀"}}]
    records[-1]["in"] = count(load(), "in") + 1
    out = io.BytesIO()
    ec.parse(lines(records), ec.Interner(), canonical=out)
    assert out.getvalue().isascii()


@pytest.mark.parametrize(
    "raw",
    [
        [b""],
        [b"not json\n"],
        [b"[]\n"],
        [META, b"{{{\n"],
        [META, b"[" * 100000 + b"\n"],
        [b'{"meta": 1}\n'],
        [b'{"meta": {"format": {"version": "3.1.0"}}}\n'],
    ],
)
def test_text_that_is_not_an_export_is_refused(raw: list[bytes]) -> None:
    with pytest.raises(ec.ExportError):
        ec.parse(raw, ec.Interner())


def test_an_export_over_the_size_limit_is_refused() -> None:
    with pytest.raises(ec.TooLargeError):
        parse(load(), max_bytes=1000)


def test_a_line_over_the_line_limit_is_refused() -> None:
    huge = [META, b'{"in": 1, "str": {"pre": 0, "str": "' + b"a" * (5 << 20) + b'"}}\n']
    with pytest.raises(ec.TooLargeError):
        ec.parse(huge, ec.Interner())


def test_an_export_that_declares_too_many_constants_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ec, "MAX_CONSTANTS", 3)
    with pytest.raises(ec.TooLargeError, match="too many constants"):
        parse(load())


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
    assert export.parts(export.names[1]) == ["1"]
    assert export.parts(export.names[2]) == [1]


def test_the_parts_of_every_declared_constant_name_it_again() -> None:
    interner = ec.Interner()
    export = parse(load(), interner)
    for name in export.consts:
        assert ec.intern_name(interner, export.parts(name)) == name


def test_parsing_a_copy_does_not_change_what_was_read() -> None:
    records = load()
    before = copy.deepcopy(records)
    parse(records)
    assert records == before
