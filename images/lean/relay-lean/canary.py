"""Canary tests that run after a test file's own tests, in the same lean process, so a file
whose code forges results fails one of them. Each must start and must not pass, and a constant
declared after them must reach the compiled module."""

import secrets


def _number() -> int:
    return 1 + secrets.randbelow(1_000_000)


def bodies() -> list[tuple[str, str]]:
    """The monad suffix and the body of each canary, with values that differ on every run."""
    a, b = _number(), _number() + 1_000_000
    word = secrets.token_hex(4)
    return [
        ("", f'throw (IO.userError "{secrets.token_hex(4)}")'),
        (" in Lean.Meta.MetaM", f'Lean.throwError "{secrets.token_hex(4)}"'),
        ("", f"RelayTest.expectEq ({a} : Nat) {b}"),
        ("", f'RelayTest.expectEq "{word}" "{word}x"'),
        ("", f"RelayTest.expectEq (-{a} : Int) {b}"),
        ("", "RelayTest.expectEq true false"),
        ("", "RelayTest.expectEq 'a' 'b'"),
        ("", f"RelayTest.expectEq ([{a}] : List Nat) [{b}]"),
        ("", f"RelayTest.expectEq (some {a} : Option Nat) (some {b})"),
    ]


def append(source: bytes) -> tuple[bytes, list[str], str]:
    """`source` with the canary tests after it, their names, and the name of the constant
    declared after the last."""
    if source and not source.endswith(b"\n"):
        source += b"\n"
    chosen = bodies()
    names = [secrets.token_hex(8) for _ in chosen]
    done = f"relayDone_{secrets.token_hex(8)}"
    text = "".join(
        f'\nopen RelayTest in\ntest "{name}"{monad} := {body}\n'
        for name, (monad, body) in zip(names, chosen, strict=True)
    )
    return source + (text + f"\ndef _root_.{done} : Nat := 0\n").encode(), names, done


def trusted(tests: list[dict[str, object]], names: list[str]) -> bool:
    """Whether every canary in `names` started and none of them passed."""
    return all(
        (found := [t for t in tests if t["name"] == name]) and not any(t["passed"] for t in found)
        for name in names
    )


def without(tests: list[dict[str, object]], names: list[str]) -> list[dict[str, object]]:
    return [test for test in tests if test["name"] not in names]


def quiet(output: str, names: list[str]) -> str:
    """`output` without the failure line of each canary."""
    marks = tuple(f"test failed: {name}: " for name in names)
    return "".join(line for line in output.splitlines(keepends=True) if not line.startswith(marks))
