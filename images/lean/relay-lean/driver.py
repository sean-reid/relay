"""The two steps relay runs a proof through, each in its own container.

build   compiles /relay/in/Proof.lean to /relay/out/Cand/Proof.olean.
verify  compiles /relay/in/Trusted.lean, compares it with /relay/in/Proof.olean, replays the
        module through the kernel, and writes one result per property to /relay/out/verdict.txt.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LEAN = "/usr/local/bin/lean"
CHECKER = "/usr/local/bin/leanchecker"
CHECK = "/opt/relay-lean/Check.lean"
FLAGS = ["-DautoImplicit=false"]
IN, OUT = (
    Path(os.environ.get("RELAY_IN", "/relay/in")),
    Path(os.environ.get("RELAY_OUT", "/relay/out")),
)
RESULT = re.compile(r"(imports|kind|statement|declarations|axioms)=[A-Za-z_.,]{1,80}")


def build() -> int:
    with tempfile.TemporaryDirectory(prefix="build-") as root:
        source = Path(root, "Cand", "Proof.lean")
        source.parent.mkdir()
        shutil.copyfile(IN / "Proof.lean", source)
        (OUT / "Cand").mkdir()
        argv = [
            LEAN,
            *FLAGS,
            "-R",
            root,
            "-o",
            str(OUT / "Cand" / "Proof.olean"),
            "Cand/Proof.lean",
        ]
        return subprocess.run(argv, cwd=root, stdin=subprocess.DEVNULL, check=False).returncode


def verify(allowed: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="verify-") as root:
        (Path(root, "Cand")).mkdir()
        (Path(root, "Trusted")).mkdir()
        shutil.copyfile(IN / "Proof.olean", Path(root, "Cand", "Proof.olean"))
        shutil.copyfile(IN / "Trusted.lean", Path(root, "Trusted", "Target.lean"))
        env = dict(os.environ, LEAN_PATH_EXTRA=root)
        compiled = subprocess.run(
            [LEAN, *FLAGS, "-R", root, "-o", "Trusted/Target.olean", "Trusted/Target.lean"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if compiled.returncode != 0:
            print("relay: the trusted file does not compile", file=sys.stderr)
            return 3
        checked = subprocess.run(
            [LEAN, "--run", CHECK, "Trusted.Target", "Cand.Proof", *allowed],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
        lines = [line for line in checked.stdout.splitlines() if RESULT.fullmatch(line)]
        if checked.returncode != 0 or len(lines) != 5:
            print(f"relay: the comparison did not finish: {checked.returncode}", file=sys.stderr)
            print(checked.stdout, file=sys.stderr)
            return 4
        replay = subprocess.run(
            [CHECKER, "Cand.Proof"], cwd=root, env=env, stdin=subprocess.DEVNULL, check=False
        )
        lines.append(f"kernel={'ok' if replay.returncode == 0 else 'rejected'}")
        (OUT / "verdict.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["build"] and len(argv) == 1:
        return build()
    if argv[:1] == ["verify"]:
        return verify(argv[1:])
    print("usage: driver.py build | verify <allowed axiom>...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
