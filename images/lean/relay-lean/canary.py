"""Canary tests that run after a test file's own tests, in the same lean process, so a file
whose code forges results fails one of them. Each must start and must not pass, and a constant
declared after them must reach the compiled module. They are given to lean on standard input, so
no file names them."""

import random
import re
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
SHADOW = re.compile(
    r"\b(?:def|abbrev|theorem|opaque|axiom|macro|syntax|notation)\s+(?:[\w.']*\.)?(\w+)"
)


def _phrase(rng: random.Random, taken: set[str]) -> str:
    while True:
        name = " ".join(rng.choice(WORDS) for _ in range(rng.choice((2, 3, 3, 4))))
        if name not in taken:
            taken.add(name)
            return name


def _forms(source: str) -> dict[str, str]:
    """How to write `expectEq`, `expect` and `throw`: bare under `open RelayTest`, and in full
    for a name the source declares itself."""
    declared = set(SHADOW.findall(source))
    full = {"expectEq": "RelayTest.expectEq", "expect": "RelayTest.expect", "throw": "_root_.throw"}
    return {name: full[name] if name in declared else name for name in full}


def bodies(source: str, rng: random.Random, taken: set[str]) -> list[tuple[str, str]]:
    """The monad suffix and the body of each canary, with values that differ on every run."""
    f = _forms(source)
    a, b = rng.randrange(1, 10**6), rng.randrange(10**6, 2 * 10**6)
    word = rng.choice(WORDS)
    return [
        ("", f'{f["throw"]} (IO.userError "{_phrase(rng, taken)}")'),
        (" in Lean.Meta.MetaM", f'Lean.throwError "{_phrase(rng, taken)}"'),
        ("", f"{f['expectEq']} ({a} : Nat) {b}"),
        ("", f'{f["expectEq"]} "{word}" "{word}s"'),
        ("", f"{f['expectEq']} (-{a} : Int) {b}"),
        ("", f"{f['expectEq']} true false"),
        ("", f"{f['expectEq']} 'a' 'b'"),
        ("", f"{f['expectEq']} ([{a}] : List Nat) [{b}]"),
        ("", f"{f['expectEq']} (some {a} : Option Nat) (some {b})"),
        ("", f"{f['expect']} (({a} : Nat) == {b})"),
    ]


def append(source: str) -> tuple[str, list[str], str]:
    """`source` with the canary tests after it, their names, and the name of the constant
    declared after the last. The first line of `source` stays the first line."""
    if source and not source.endswith("\n"):
        source += "\n"
    rng = random.Random(secrets.token_bytes(16))
    taken = set(source.split('"'))
    chosen = bodies(source, rng, taken)
    names = [_phrase(rng, taken) for _ in chosen]
    done = f"relayDone_{secrets.token_hex(8)}"
    text = "".join(
        f'\nopen RelayTest in\ntest "{name}"{monad} := {body}\n'
        for name, (monad, body) in zip(names, chosen, strict=True)
    )
    return source + text + f"\ndef _root_.{done} : Nat := 0\n", names, done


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
