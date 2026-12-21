"""Canary tests that run after a test file's own tests, in the same lean process, so a file
whose code forges results fails one of them. Each must start and must not pass."""

import secrets

PREFIX = "relay-canary-"
BODIES = (
    ("", 'throw (IO.userError "canary")'),
    (" in Lean.Meta.MetaM", 'Lean.throwError "canary"'),
    ("", "expectEq (0 : Nat) 1"),
    ("", 'expectEq "a" "b"'),
)


def append(source: bytes) -> tuple[bytes, list[str]]:
    """`source` with the canary tests after it, and their names."""
    if source and not source.endswith(b"\n"):
        source += b"\n"
    names = [PREFIX + secrets.token_hex(8) for _ in BODIES]
    text = "".join(
        f'\nopen RelayTest in\ntest "{name}"{monad} := {body}\n'
        for name, (monad, body) in zip(names, BODIES, strict=True)
    )
    return source + text.encode(), names


def trusted(tests: list[dict[str, object]], names: list[str]) -> bool:
    """Whether every canary in `names` started and none of them passed."""
    return all(
        (found := [t for t in tests if t["name"] == name]) and not any(t["passed"] for t in found)
        for name in names
    )


def without(tests: list[dict[str, object]], names: list[str]) -> list[dict[str, object]]:
    return [test for test in tests if test["name"] not in names]
