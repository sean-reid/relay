"""One small valid lock for each language, and what a repository commits instead of fetching, so
that a test can be run over every registered ecosystem."""

import json
from dataclasses import dataclass, field, replace

from deps_go_lock import SYNC, TEXT, gomod, sums
from deps_node_support import lock as npm_lock
from deps_node_support import package as npm_package
from deps_support import PYPROJECT, wheel
from deps_support import lock as uv_lock

from relay_controller.deps import ECOSYSTEMS
from relay_controller.deps_rust import CRATES
from relay_controller.deps_types import Ecosystem

H = "a" * 64


def crate(name: str, version: str, *, registry: bool = True) -> str:
    lines = ["[[package]]", f'name = "{name}"', f'version = "{version}"']
    if registry:
        lines += [f'source = "{CRATES}"', f'checksum = "{H}"']
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Case:
    """The files of a repository whose lock an ecosystem uses, the directories whose committed
    copy wins over it, and the files of the lock that stay strict."""

    ecosystem: Ecosystem
    files: dict[str, bytes]
    committed: dict[str, bytes] = field(default_factory=dict)
    strict: tuple[str, ...] = ()
    foreign: dict[str, bytes] = field(default_factory=dict)


def cases() -> dict[str, Case]:
    by_name = {eco.name: eco for eco in ECOSYSTEMS}
    built = wheel("relaytest_pkg")
    node = Case(
        by_name["node"],
        {
            "package.json": json.dumps(
                {"name": "app", "dependencies": {"left-pad": "1.0.0"}}
            ).encode(),
            "package-lock.json": npm_lock(
                {"node_modules/left-pad": npm_package("left-pad")},
                {"dependencies": {"left-pad": "1.0.0"}},
            ),
        },
        committed={".npm-cache/index.txt": b"x"},
        foreign={"yarn.lock": b"x"},
        strict=("package-lock.json", "npm-shrinkwrap.json"),
    )
    return {
        "python": Case(
            by_name["python"],
            {"uv.lock": uv_lock({"relaytest-pkg": built}), "pyproject.toml": PYPROJECT},
            strict=("uv.lock",),
        ),
        "node": node,
        "node-browser": replace(node, ecosystem=by_name["node-browser"]),
        "go": Case(
            by_name["go"],
            {
                "go.mod": gomod(
                    f"require ({chr(10)}\t{TEXT}{chr(10)}\t{SYNC} // indirect{chr(10)})"
                ),
                "go.sum": sums(TEXT, SYNC),
            },
            committed={"vendor/modules.txt": b"# x\n"},
            strict=("go.sum",),
        ),
        "rust": Case(
            by_name["rust"],
            {
                "Cargo.lock": (
                    "version = 4\n\n"
                    + crate("app", "0.1.0", registry=False)
                    + crate("serde", "1.0.230")
                ).encode(),
                "Cargo.toml": b'[package]\nname = "app"\nversion = "0.1.0"\n'
                b'[dependencies]\nserde = "1"\n',
            },
            committed={
                ".cargo/config.toml": b'[source.crates-io]\nreplace-with = "v"\n'
                b'[source.v]\ndirectory = "vendor"\n',
                "vendor/serde/Cargo.toml": b"x",
            },
            strict=("Cargo.lock",),
        ),
        "tofu": Case(
            by_name["tofu"],
            {
                ".terraform.lock.hcl": (
                    'provider "registry.opentofu.org/hashicorp/null" {\n'
                    '  version = "3.3.2"\n  hashes = [\n    "zh:' + H + '",\n  ]\n}\n'
                ).encode()
            },
            committed={".tofu-mirror/registry.opentofu.org/index.json": b"x"},
            strict=(".terraform.lock.hcl",),
        ),
    }
