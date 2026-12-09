"""The variables an environment may declare, and the names a sandbox sets itself."""

import re
from collections.abc import Mapping

RESERVED = frozenset({"HOME", "PATH", "RELAY_IN", "RELAY_OUT", "RELAY_GATEWAY_URL", "HOSTNAME"})
MAX_VARIABLES = 32
MAX_VARIABLE_BYTES = 4096
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DANGEROUS = re.compile(
    r"LD_.*|.*_PROXY|PYTHONPATH|PYTHONSTARTUP|PYTHONHOME|BASH_ENV|ENV|DOCKER_.*", re.IGNORECASE
)


def check_names(env: Mapping[str, str]) -> None:
    for name, value in env.items():
        if not NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not an environment variable name")
        if name in RESERVED:
            raise ValueError(f"{name} is set by the sandbox")
        if "\n" in value or "\0" in value:
            raise ValueError(f"the value of {name} holds a newline or a NUL")


def check_variables(variables: Mapping[str, str]) -> None:
    """Refuse variables an environment may not declare: a name or value that is not a string
    UTF-8 can encode, a bad name, a value with a newline, carriage return or NUL, a name the
    sandbox sets or that starts with RELAY_, more than 32 variables or 4,096 bytes. Names that
    redirect what the trusted checks load or reach (DANGEROUS) are refused too: a preloaded
    library, a changed library or Python path, a startup script, a proxy or the Docker client
    would let an image change what a verifier runs or where it connects."""
    for name, value in variables.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError(f"{name!r} and its value must both be strings")
        for text in (name, value):
            try:
                text.encode()
            except UnicodeEncodeError:
                raise ValueError(f"{name!r} or its value cannot be encoded as UTF-8") from None
    check_names(variables)
    for name, value in variables.items():
        if name.startswith("RELAY_"):
            raise ValueError(f"{name} is in the RELAY_ namespace, which the sandbox owns")
        if DANGEROUS.fullmatch(name):
            raise ValueError(f"{name} changes what the checks load or reach, so it is refused")
        if "\r" in value:
            raise ValueError(f"the value of {name} holds a carriage return")
    if len(variables) > MAX_VARIABLES:
        raise ValueError(
            f"an environment may declare {MAX_VARIABLES} variables, not {len(variables)}"
        )
    size = sum(len(k.encode()) + len(v.encode()) for k, v in variables.items())
    if size > MAX_VARIABLE_BYTES:
        raise ValueError(
            f"an environment's variables may total {MAX_VARIABLE_BYTES} bytes, not {size}"
        )
