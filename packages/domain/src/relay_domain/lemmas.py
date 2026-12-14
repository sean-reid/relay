"""A lemma a Lean task's split proves on the way to the approved theorem, and the checks that pin it.

A lemma's statement is pinned the way an approved one is: its checks hold the trusted text,
keyed by its hash, and compare what the sub-task writes against it. The checks are derived from
the approved checks of the split task, so a lemma can run in no other environment, no longer, and
with no wider axioms than the task it serves.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from pydantic import Field, ValidationError, field_validator

from relay_domain.acceptance import CheckAdapter, CheckDefinition, theorem_name
from relay_domain.base import Contract
from relay_domain.identifiers import RelativePath
from relay_domain.lean_checks import proof_check_set
from relay_domain.lean_imports import (
    LIBRARY_ROOTS,
    HeaderError,
    header_imports,
    held_landing,
    module_path,
)
from relay_domain.lean_scan import live_tokens
from relay_domain.lean_source import qualified_sorry_theorems, theorem_matches
from relay_domain.loading import explain

MAX_STATEMENT_CHARS = 32_000
UNREVIEWED = frozenset(
    {
        "axiom",
        "macro",
        "macro_rules",
        "elab",
        "elab_rules",
        "syntax",
        "implemented_by",
        "initialize",
        "builtin_initialize",
        "unsafe",
        "extern",
        "run_cmd",
        "run_elab",
        "run_meta",
    }
)


class Lemma(Contract):
    """What a sub-task proves: `statement` is the whole Lean file `proof_file` holds once the
    sub-task is done, with the proof of `theorem` left to `sorry`."""

    proof_file: RelativePath
    theorem: str
    statement: str = Field(min_length=1, max_length=MAX_STATEMENT_CHARS)
    allowed_axioms: tuple[str, ...] | None = Field(
        default=None,
        description="Axioms the proof may use; the task's own when left out, never more.",
    )

    @field_validator("theorem")
    @classmethod
    def _name_the_driver_can_find(cls, value: str) -> str:
        return theorem_name(value)

    @field_validator("statement")
    @classmethod
    def _text(cls, value: str) -> str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("a lemma's statement must be text") from None
        return value

    @property
    def target(self) -> str:
        return f"trusted/{PurePosixPath(self.proof_file).name}"

    @property
    def statement_bytes(self) -> bytes:
        return self.statement.encode("utf-8")

    def names(self, theorem: str) -> bool:
        """Whether `theorem` and this lemma's theorem can be the same name: one is the other, or
        ends in it, as the driver reads a name."""
        found = [
            self.theorem,
            *theorem_matches(self.theorem, qualified_sorry_theorems(self.statement)),
        ]
        return any(
            theorem_matches(theorem, [name]) or theorem_matches(name, [theorem]) for name in found
        )


@dataclass(frozen=True)
class Inherited:
    """What a lemma keeps from the task it serves, read off the task's approved Lean checks."""

    challenge: CheckDefinition
    axioms: tuple[str, ...]
    build_seconds: int
    check_seconds: int


def inherited(checks: Sequence[CheckDefinition]) -> Inherited | None:
    """The settings of a task's approved Lean checks, or None when it has no statement check."""
    challenge = next((c for c in checks if c.adapter is CheckAdapter.LEAN_CHALLENGE), None)
    if challenge is None:
        return None
    axioms = next((c for c in checks if c.adapter is CheckAdapter.LEAN_AXIOMS), None)
    build = next((c for c in checks if c.adapter is CheckAdapter.LEAN_BUILD), challenge)
    return Inherited(
        challenge,
        axioms.allowed_axioms if axioms else (),
        build.timeout_seconds,
        challenge.timeout_seconds,
    )


@dataclass(frozen=True)
class DerivedLemma:
    """The checks of one lemma and the trusted files they pin that the plan itself supplies:
    `owned` are the statements of earlier lemmas its statement imports, by where each lands, and
    `inherited_landings` where the task's own statement check holds the files it pins, which the
    lemma's check pins too."""

    name: str
    lemma: Lemma
    checks: tuple[CheckDefinition, ...]
    upstream: tuple[dict[str, Any], ...]
    owned: dict[str, bytes] = field(default_factory=dict)
    inherited_landings: tuple[str, ...] = ()

    @property
    def files(self) -> dict[str, bytes]:
        """Every file the plan supplies for the lemma's statement check, by landing."""
        return {self.lemma.target: self.lemma.statement_bytes, **self.owned}


def _file_of(module: str, proof_file: str) -> bool:
    path = module_path(module)
    return proof_file == path or proof_file.endswith("/" + path)


def derive_lemma(
    name: str, lemma: Lemma, base: Inherited, earlier: Sequence[DerivedLemma]
) -> tuple[DerivedLemma | None, list[str]]:
    """The checks of `lemma`, named after the sub-task `name`, with what is wrong with it.

    `earlier` holds the lemmas the sub-task waits for, whose files its statement may import."""
    problems: list[str] = []
    theorems = qualified_sorry_theorems(lemma.statement)
    found = theorem_matches(lemma.theorem, theorems)
    if len(found) != 1 or len(theorems) != 1:
        held = ", ".join(theorems) if theorems else "none"
        problems.append(
            f"the statement of {name} must leave exactly the theorem {lemma.theorem} to sorry; "
            f"it leaves {held}"
        )
    if used := sorted({token for token, _ in live_tokens(lemma.statement)} & UNREVIEWED):
        problems.append(
            f"the statement of {name} uses {', '.join(used)}, which could carry code nobody reviewed"
        )
    if lemma.allowed_axioms is not None and not set(lemma.allowed_axioms) <= set(base.axioms):
        problems.append(f"{name} allows axioms the task does not")
    try:
        imports = header_imports(lemma.statement)
    except HeaderError as error:
        problems.append(f"the statement of {name} {error}")
        imports = []
    upstream = [item.model_dump(mode="json", exclude_none=True) for item in base.challenge.upstream]
    owned: dict[str, bytes] = {}
    for module in imports:
        if module.split(".")[0] in LIBRARY_ROOTS or any(i["module"] == module for i in upstream):
            continue
        owner = next((e for e in earlier if _file_of(module, e.lemma.proof_file)), None)
        if owner is None:
            problems.append(
                f"the statement of {name} imports {module}, which is no library, no file the "
                "task's checks pin and no file of a lemma it waits for"
            )
            continue
        for item in owner.upstream:
            if not any(each["module"] == item["module"] for each in upstream):
                upstream.append(item)
        owned |= owner.owned
        owned[held_landing(module)] = owner.lemma.statement_bytes
        upstream.append(
            {
                "module": module,
                "path": owner.lemma.proof_file,
                "sha256": hashlib.sha256(owner.lemma.statement_bytes).hexdigest(),
                "owner": owner.name,
            }
        )
    if problems:
        return None, problems
    raw = proof_check_set(
        name,
        lemma.proof_file,
        lemma.statement_bytes,
        found[0],
        target=lemma.target,
        held_out=f"heldout/{name}",
        build_seconds=base.build_seconds,
        check_seconds=base.check_seconds,
        axioms=base.axioms if lemma.allowed_axioms is None else lemma.allowed_axioms,
        environment=base.challenge.environment,
        upstream=upstream,
    )
    try:
        checks = tuple(CheckDefinition.model_validate(item) for item in raw)
    except ValidationError as error:
        return None, [f"the checks of {name} are not valid: {explain(error)}"]
    landings = tuple(held_landing(item.module) for item in base.challenge.upstream)
    return DerivedLemma(name, lemma, checks, tuple(upstream), owned, landings), []
