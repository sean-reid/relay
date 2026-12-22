"""The environments a handoff may name, the same ones the controller can start."""

SHELL = "shell@project"
LEAN = "lean@4.36.0"
LEAN_CORE = "lean@4.37.0"
GENERIC = "generic@1"
GO = "go@1.27"
RUST = "rust@1.100"
NODE = "node@26"
NODE_BROWSER = "node@26-browser"
OPS = "ops@1"
TOFU = "tofu@1"
LEAN_VERSION = "4.36.0"
LEAN_CORE_VERSION = "4.37.0"
GO_VERSION = "1.27.4"
RUST_VERSION = "1.100.1"
NODE_VERSION = "26.14.0"
PYTHON_VERSION = "3.12"
ENVIRONMENT_NAMES = (SHELL, LEAN, LEAN_CORE, GENERIC, GO, RUST, NODE, NODE_BROWSER, OPS, TOFU)
NODE_ENVIRONMENTS = (NODE, NODE_BROWSER)
LEAN_ENVIRONMENTS = (LEAN, LEAN_CORE)
FORBIDDEN_AXIOMS = ("sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler")


def environment_problem(name: str, what: str, lean: bool = False) -> str | None:
    """Why `name` cannot be the environment of `what`, or None."""
    if name not in ENVIRONMENT_NAMES:
        return f"{what} names the environment {name}, which does not exist"
    if lean and name not in LEAN_ENVIRONMENTS:
        return f"{what} needs a Lean environment, not {name}"
    if lean and name != LEAN:
        return f"{what} is for a proof, which runs in {LEAN}, not {name}"
    return None
