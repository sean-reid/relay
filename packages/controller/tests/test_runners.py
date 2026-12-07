import os
import random
import time
from itertools import pairwise

import pytest
from check_support import definition

from relay_controller.runners import PYTHONS, Runner, _pytest_args, invocation, recognise
from relay_domain.environments import GENERIC, GO, NODE, RUST, SHELL

CASES = [
    (SHELL, ("pytest", "-q"), Runner.PYTEST),
    (GENERIC, ("python3", "-m", "pytest", "tests"), Runner.PYTEST),
    (SHELL, ("uv", "run", "pytest"), Runner.PYTEST),
    (SHELL, ("python3", "-m", "unittest"), Runner.UNKNOWN),
    (SHELL, ("sh", "-c", "pytest"), Runner.UNKNOWN),
    (GO, ("go", "test", "./..."), Runner.GO),
    (GO, ("go", "test", "-json", "./..."), Runner.UNKNOWN),
    (GO, ("go", "vet", "./..."), Runner.UNKNOWN),
    (GO, ("sh", "-c", "go test ./..."), Runner.UNKNOWN),
    (SHELL, ("go", "test", "./..."), Runner.UNKNOWN),
    (RUST, ("cargo", "test"), Runner.CARGO),
    (RUST, ("cargo", "+stable", "test", "--lib"), Runner.CARGO),
    (RUST, ("cargo", "nextest", "run"), Runner.UNKNOWN),
    (RUST, ("cargo", "build"), Runner.UNKNOWN),
    (NODE, ("npx", "vitest", "run"), Runner.VITEST),
    (NODE, ("npx", "--no", "vitest"), Runner.VITEST),
    (NODE, ("vitest", "run", "test/a.test.ts"), Runner.VITEST),
    (NODE, ("vitest", "bench"), Runner.UNKNOWN),
    (NODE, ("node", "--test", "test/a.test.js"), Runner.NODE_TEST),
    (NODE, ("node", "script.js"), Runner.UNKNOWN),
    (NODE, ("npm", "test"), Runner.UNKNOWN),
    (NODE, ("npm", "run", "test"), Runner.UNKNOWN),
    (NODE, ("sh", "-c", "vitest run"), Runner.UNKNOWN),
    (NODE, ("npx", "tsc"), Runner.UNKNOWN),
    (SHELL, ("true",), Runner.UNKNOWN),
]


@pytest.mark.parametrize(("environment", "argv", "expected"), CASES)
def test_the_runner_is_read_from_the_environment_and_argv(
    environment: str, argv: tuple[str, ...], expected: Runner
) -> None:
    assert recognise(definition(*argv, environment=environment)) is expected


def test_the_arguments_are_what_follows_the_runner() -> None:
    assert invocation(definition("go", "test", "-count=1", "./a", environment=GO)).args == (
        "-count=1",
        "./a",
    )
    assert invocation(definition("cargo", "test", "--test", "x", environment=RUST)).args == (
        "--test",
        "x",
    )
    assert invocation(definition("uv", "run", "pytest", "-k", "x")).args == ("-k", "x")
    assert invocation(definition("python3", "-m", "pytest", "t")).args == ("t",)
    assert invocation(definition("npx", "vitest", "run", "a", environment=NODE)).args == ("a",)
    assert invocation(definition("node", "--test", "a.js", environment=NODE)).args == ("a.js",)


def reference(argv: tuple[str, ...]) -> tuple[str, ...] | None:
    """The recursive reading of `_pytest_args` that the linear one replaced."""
    if not argv:
        return None
    program = os.path.basename(argv[0])
    if program in ("pytest", "py.test"):
        return argv[1:]
    if PYTHONS.fullmatch(program):
        rest = argv[1:]
        for at, token in enumerate(rest):
            if token in ("-mpytest", "-mpy.test"):
                return rest[at + 1 :]
        for at, (first, second) in enumerate(pairwise(rest)):
            if first == "-m" and second in ("pytest", "py.test"):
                return rest[at + 2 :]
        return None
    if program in ("uv", "uvx"):
        rest = argv[1:]
        if "--" in rest:
            return reference(rest[rest.index("--") + 1 :])
        for at in range(len(rest)):
            found = reference(rest[at:])
            if found is not None:
                return found
    return None


def test_the_linear_reading_gives_the_answers_of_the_recursive_one() -> None:
    words = ["uv", "uvx", "run", "pytest", "py.test", "python3", "-m", "-mpytest", "--", "x", "-q"]
    chooser = random.Random(7)
    for _ in range(4000):
        argv = tuple(chooser.choice(words) for _ in range(chooser.randint(0, 9)))
        assert _pytest_args(argv) == reference(argv), argv


def test_a_long_chain_of_uv_is_read_in_linear_time() -> None:
    argv = (*("uv",) * 20000, "run", "pytest", "-q")
    started = time.monotonic()
    assert _pytest_args(argv) == ("-q",)
    assert _pytest_args((*("uv",) * 20000, "run")) is None
    assert _pytest_args(("python3",) * 20000) is None
    assert time.monotonic() - started < 2
