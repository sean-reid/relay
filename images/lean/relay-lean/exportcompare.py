"""Compare a candidate's export with the trusted side's. Standard library only.

The trusted export holds the targets and every constant of the candidate's export that the
trusted environment also has. The rule that follows from it: a constant the trusted side has
must be identical in the candidate, a theorem it proves by sorry excepted, which needs only the
same statement; one it lacks may be added, but only as a definition, a
theorem, an opaque constant or an inductive type with its constructors and recursors, and never
as an axiom, a quotient, or anything the kernel does not vouch for. A theorem the trusted side
proves by sorry, a target or not, may have any proof, which the kernel and the axioms check judge.
"""

from collections.abc import Callable, Iterable

from exportmodel import NAMED_AXIOMS, Entry, TrustedSideError, intern_name
from exportreader import Export

NEW_KINDS = {"def", "thm", "opaque", "inductive"}
PIECES = {"ctor", "rec"}


def closure(
    export: Export, exprs: Iterable[int], statement_only: Callable[[int], bool] | None = None
) -> tuple[set[int], set[int]]:
    """The constants that `exprs` depend on, all the way down, and those of them `export`
    does not declare. Of a constant for which `statement_only` holds, only its type is followed."""
    keys = export.interner.keys
    seen_exprs: set[int] = set()
    found: set[int] = set()
    missing: set[int] = set()
    pending_names: list[int] = []
    pending_exprs = list(exprs)
    while pending_exprs or pending_names:
        while pending_names:
            name = pending_names.pop()
            if name in found or name in missing:
                continue
            entry = export.consts.get(name)
            if entry is None:
                missing.add(name)
                continue
            found.add(name)
            pending_exprs.extend(
                entry.roots[:1] if statement_only and statement_only(name) else entry.roots
            )
            pending_names.extend(entry.links)
        while pending_exprs:
            expr = pending_exprs.pop()
            if expr in seen_exprs:
                continue
            seen_exprs.add(expr)
            key = keys[expr]
            tag = key[0]
            if tag == "const":
                pending_names.append(key[1])
            elif tag in ("app", "lam", "forallE", "let"):
                pending_exprs.extend(key[1:])
            elif tag == "proj":
                pending_names.append(key[1])
                pending_exprs.append(key[3])
    return found, missing


def check_targets(reference: Export, targets: list[int]) -> None:
    """Raises TrustedSideError unless the reference declares every target as a closed theorem."""
    for target in targets:
        entry = reference.consts.get(target)
        if entry is None or entry.kind != "thm":
            raise TrustedSideError("the reference lacks a target theorem")
    if closure(reference, [reference.consts[t].roots[0] for t in targets])[1]:
        raise TrustedSideError("the reference export is not closed")


def _axiom_line(candidate: Export, reference: Export, allowed: set[str]) -> str:
    bad = set()
    for name, entry in candidate.consts.items():
        if entry.kind != "axiom":
            continue
        text = candidate.text_of(name)
        theirs = reference.consts.get(name)
        genuine = theirs is not None and theirs.sig == entry.sig
        if text not in allowed or not genuine:
            bad.add(text if text in NAMED_AXIOMS and genuine else "other")
    return ",".join(sorted(bad)) if bad else "ok"


def _pending(reference: Export, entry: Entry) -> bool:
    """Whether the theorem `entry` of the trusted side is proved by sorry: its own proof term
    holds the sorry axiom."""
    sorry = intern_name(reference.interner, ["sorryAx"])
    keys = reference.interner.keys
    seen: set[int] = set()
    pending = [entry.roots[1]]
    while pending:
        expr = pending.pop()
        if expr in seen:
            continue
        seen.add(expr)
        key = keys[expr]
        if key[0] == "const" and key[1] == sorry:
            return True
        if key[0] in ("app", "lam", "forallE", "let"):
            pending.extend(key[1:])
        elif key[0] == "proj":
            pending.append(key[3])
    return False


def _same(name: int, theirs: Entry, mine: Entry, pending: Callable[[int], bool]) -> bool:
    """Whether the candidate's constant is the trusted one: every detail equal, except that a
    theorem the trusted side proves by sorry may have any proof, which the kernel and the
    axioms check judge."""
    if theirs.sig == mine.sig:
        return True
    return (
        theirs.kind == "thm" and mine.kind == "thm" and theirs.stmt == mine.stmt and pending(name)
    )


def _acceptable_new(reference: Export, entry: Entry) -> bool:
    """Whether a constant the trusted side lacks may be added."""
    if entry.unsafe:
        return False
    if entry.kind in NEW_KINDS:
        return entry.kind != "inductive" or _block_is_new(reference, entry)
    return entry.kind in PIECES and _block_is_new(reference, entry)


def _block_is_new(reference: Export, entry: Entry) -> bool:
    """Whether every type of the inductive record `entry` came in is new to the trusted side,
    so that nothing is added to a type the trusted side already has."""
    return bool(entry.block) and not any(name in reference.consts for name in entry.block)


def _unsafe_in_closure(reference: Export, candidate: Export, targets: list[int]) -> bool:
    """Whether what the targets use includes anything unsafe that is not the trusted side's own."""
    roots: list[int] = []
    for target in targets:
        if (entry := candidate.consts.get(target)) is not None:
            roots.extend(entry.roots)
    used, _ = closure(candidate, roots)
    for name in used:
        entry = candidate.consts[name]
        theirs = reference.consts.get(name)
        if entry.unsafe and (theirs is None or theirs.sig != entry.sig):
            return True
    return False


def compare(
    reference: Export, candidate: Export, targets: list[int], allowed: Iterable[str]
) -> dict[str, str]:
    """The result of every property that needs only the two exports; `reference` is trusted.

    A target is a theorem the reference declares. The candidate must declare a theorem of the
    same name and statement. Every other candidate constant is judged by the rule in the module
    doc. Raises TrustedSideError when the reference itself is unfit.
    """
    check_targets(reference, targets)
    statements = [reference.consts[target].roots[0] for target in targets]
    asked: dict[int, bool] = {}

    def pending(name: int) -> bool:
        if name not in asked:
            entry = reference.consts[name]
            asked[name] = entry.kind == "thm" and _pending(reference, entry)
        return asked[name]

    needed, _ = closure(reference, statements, pending)
    targeted = set(targets)
    kind, statement, declarations = "ok", "ok", "ok"
    for target in targets:
        mine = candidate.consts.get(target)
        if mine is None or mine.kind != "thm":
            kind = "not_a_theorem"
        elif mine.stmt != reference.consts[target].stmt:
            statement = "changed"
    for name in needed - targeted:
        theirs = candidate.consts.get(name)
        if theirs is None or not _same(name, reference.consts[name], theirs, pending):
            declarations = "changed"
    for name, entry in candidate.consts.items():
        if name in targeted:
            continue
        trusted = reference.consts.get(name)
        if trusted is None:
            if not _acceptable_new(reference, entry):
                declarations = "changed"
        elif not _same(name, trusted, entry, pending):
            declarations = "changed"
    if declarations == "ok" and _unsafe_in_closure(reference, candidate, targets):
        declarations = "changed"
    return {
        "kind": kind,
        "statement": statement,
        "declarations": declarations,
        "axioms": _axiom_line(candidate, reference, set(allowed)),
    }
