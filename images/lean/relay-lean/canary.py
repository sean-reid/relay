"""Canary tests that run after a test file's own tests, in the same lean process, so a file
whose code forges results fails one of them. Each must start and must not pass, and a constant
declared after them must reach the compiled module. They are given to lean on standard input, so
no file names them."""

import random
import secrets

WORDS = [
    "adds",
    "avoids",
    "builds",
    "checks",
    "clamps",
    "closes",
    "counts",
    "covers",
    "drops",
    "empties",
    "encodes",
    "ends",
    "fills",
    "finds",
    "flips",
    "folds",
    "forwards",
    "groups",
    "handles",
    "holds",
    "joins",
    "keeps",
    "limits",
    "loads",
    "maps",
    "matches",
    "merges",
    "moves",
    "orders",
    "pads",
    "parses",
    "reads",
    "rejects",
    "removes",
    "repeats",
    "resets",
    "returns",
    "reverses",
    "rounds",
    "scans",
    "sets",
    "shifts",
    "skips",
    "sorts",
    "splits",
    "stores",
    "sums",
    "swaps",
    "takes",
    "trims",
    "updates",
    "wraps",
    "zero",
    "one",
    "two",
    "three",
    "small",
    "large",
    "empty",
    "single",
    "first",
    "last",
    "both",
    "each",
    "every",
    "any",
    "all",
    "no",
    "negative",
    "positive",
    "nested",
    "sorted",
    "unsorted",
    "shared",
    "default",
    "simple",
    "basic",
    "long",
    "short",
    "odd",
    "even",
    "input",
    "output",
    "list",
    "pair",
    "value",
    "index",
    "key",
    "table",
    "row",
    "column",
    "range",
    "prefix",
    "suffix",
    "header",
    "count",
    "total",
    "step",
    "state",
    "twice",
    "once",
    "again",
]


def _phrase(rng: random.Random, taken: set[str]) -> str:
    while True:
        name = " ".join(rng.choice(WORDS) for _ in range(rng.choice((2, 3, 3, 4))))
        if name not in taken:
            taken.add(name)
            return name


def bodies(rng: random.Random, taken: set[str]) -> list[tuple[str, str]]:
    """The monad suffix and the body of each canary, with values that differ on every run."""
    a, b = rng.randrange(1, 10**6), rng.randrange(10**6, 2 * 10**6)
    word = rng.choice(WORDS)
    eq = "RelayTest.expectEq"
    return [
        ("", f'MonadExcept.throw (IO.userError "{_phrase(rng, taken)}")'),
        (" in Lean.Meta.MetaM", f'Lean.throwError "{_phrase(rng, taken)}"'),
        ("", f"{eq} ({a} : Nat) {b}"),
        ("", f'{eq} "{word}" "{word}s"'),
        ("", f"{eq} (-{a} : Int) {b}"),
        ("", f"{eq} true false"),
        ("", f"{eq} 'a' 'b'"),
        ("", f"{eq} ([{a}] : List Nat) [{b}]"),
        ("", f"{eq} (some {a} : Option Nat) (some {b})"),
        ("", f"RelayTest.expect (({a} : Nat) == {b})"),
    ]


def append(source: bytes) -> tuple[bytes, list[str], str]:
    """`source` with the canary tests after it, their names, and the name of the constant
    declared after the last. The bytes of `source` are kept as they are."""
    if source and not source.endswith(b"\n"):
        source += b"\n"
    rng = random.Random(secrets.token_bytes(16))
    taken = set(source.decode("utf-8", errors="replace").split('"'))
    chosen = bodies(rng, taken)
    names = [_phrase(rng, taken) for _ in chosen]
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
