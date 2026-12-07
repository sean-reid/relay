import pytest
from check_support import definition

from relay_controller.runners import Runner, invocation, recognise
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
