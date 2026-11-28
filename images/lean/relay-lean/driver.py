"""The two steps relay runs a proof through, each in its own container.

build   compiles /relay/in/Proof.lean, then writes /relay/out/proof.export: the lean4export text
        of the theorems the trusted file leaves to prove and everything they depend on.
verify  reads /relay/in/proof.export as text only, exports the same theorems from the trusted
        file, compares the two, and checks the export with nanoda. It writes one result per
        property to /relay/out/verdict.txt. No compiled module of the candidate is read.

Exit codes: 0 done, 1 the proof does not compile, 3 the trusted file is not usable,
5 the export could not be made.
"""

import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import exportcheck

LEAN = "/usr/local/bin/lean"
EXPORTER = "/usr/local/bin/leanexport"
CHECKER = "/opt/lean/bin/nanoda_bin"
TARGETS = "/opt/relay-lean/Targets.lean"
FLAGS = ["-DautoImplicit=false"]
IN, OUT = (
    Path(os.environ.get("RELAY_IN", "/relay/in")),
    Path(os.environ.get("RELAY_OUT", "/relay/out")),
)
MAX_FILE_BYTES = 1 << 30
MAX_TARGETS = 64


def _peak() -> int:
    try:
        return int(Path("/sys/fs/cgroup/memory.peak").read_text())
    except (OSError, ValueError):
        return 0


class _Clock:
    """Each phase's duration and the container's peak memory so far, for the log."""

    def __init__(self) -> None:
        self.last = time.monotonic()

    def note(self, label: str, size: int = 0) -> None:
        now = time.monotonic()
        print(
            f"relay-time {label} {now - self.last:.1f}s peak {_peak() >> 20}MiB size {size}",
            file=sys.stderr,
            flush=True,
        )
        self.last = now


def _limit_files() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))


def _run(argv: list[str], extra: str = "", **options: object) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, LEAN_PATH_EXTRA=extra) if extra else dict(os.environ)
    return subprocess.run(  # type: ignore[call-overload,no-any-return]
        argv, env=env, stdin=subprocess.DEVNULL, check=False, preexec_fn=_limit_files, **options
    )


def _compile(root: Path, module: str) -> bool:
    path = module.replace(".", "/")
    argv = [LEAN, *FLAGS, "-R", str(root), "-o", f"{path}.olean", f"{path}.lean"]
    return _run(argv, str(root), cwd=root).returncode == 0


def _targets(root: Path) -> list[str] | None:
    """The theorems the trusted file proves by sorry, or None when there are none."""
    done = _run(
        [LEAN, "--run", TARGETS, "Trusted.Target"],
        str(root),
        cwd=root,
        stdout=subprocess.PIPE,
        text=True,
    )
    names = [line for line in done.stdout.splitlines() if line]
    return names if done.returncode == 0 and 0 < len(names) <= MAX_TARGETS else None


def _export(
    root: Path, module: str, names: list[str], destination: Path, whole: bool = False
) -> bool:
    """Write the export of `names`. The exporter panics and still exits 0 when a name is
    missing, so `whole` also refuses any panic: the trusted side must not export less than it
    was asked for."""
    with destination.open("wb") as handle:
        done = _run(
            [EXPORTER, module, "--", *names],
            str(root),
            cwd=root,
            stdout=handle,
            stderr=subprocess.PIPE,
            text=True,
        )
    return done.returncode == 0 and not (whole and "PANIC" in done.stderr)


def _trusted(root: Path) -> list[str] | None:
    """Lay out the trusted file under `root` and find its targets; None when it is unusable."""
    (root / "Trusted").mkdir()
    shutil.copyfile(IN / "Trusted.lean", root / "Trusted" / "Target.lean")
    clock = _Clock()
    if not _compile(root, "Trusted.Target"):
        return None
    clock.note("compile-trusted")
    found = _targets(root)
    clock.note("targets")
    return found


def build() -> int:
    with tempfile.TemporaryDirectory(prefix="build-") as scratch:
        trusted, candidate = Path(scratch, "trusted"), Path(scratch, "candidate")
        trusted.mkdir()
        (candidate / "Cand").mkdir(parents=True)
        names = _trusted(trusted)
        if names is None:
            return 3
        shutil.copyfile(IN / "Proof.lean", candidate / "Cand" / "Proof.lean")
        clock = _Clock()
        if not _compile(candidate, "Cand.Proof"):
            return 1
        clock.note("compile-candidate")
        made = _export(candidate, "Cand.Proof", names, OUT / "proof.export")
        clock.note("export-candidate", (OUT / "proof.export").stat().st_size)
        return 0 if made else 5


def _nanoda(export: Path, allowed: list[str], config: Path) -> bool:
    config.write_text(
        json.dumps(
            {
                "export_file_path": str(export),
                "permitted_axioms": allowed,
                "unpermitted_axiom_hard_error": True,
                "nat_extension": True,
                "string_extension": True,
            }
        ),
        encoding="utf-8",
    )
    return (
        subprocess.run([CHECKER, str(config)], check=False, stdin=subprocess.DEVNULL).returncode
        == 0
    )


def _verdict(lines: list[str]) -> None:
    (OUT / "verdict.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def verify(allowed: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="verify-") as scratch:
        root = Path(scratch)
        names = _trusted(root)
        if names is None:
            return 3
        reference_file = root / "reference.export"
        interner = exportcheck.Interner()
        clock = _Clock()
        try:
            if not _export(root, "Trusted.Target", names, reference_file, whole=True):
                return 3
            clock.note("export-reference", reference_file.stat().st_size)
            reference = exportcheck.read(str(reference_file), interner)
            clock.note("parse-reference")
        except exportcheck.ExportError:
            return 3
        try:
            candidate = exportcheck.read(str(IN / "proof.export"), interner)
            clock.note("parse-candidate", (IN / "proof.export").stat().st_size)
            found = exportcheck.compare(reference, candidate, names, allowed)
            clock.note("compare")
        except exportcheck.TooLargeError:
            _verdict(["export=too_large"])
            return 0
        except (exportcheck.ExportError, MemoryError, RecursionError):
            _verdict(["export=malformed"])
            return 0
        kernel = _nanoda(IN / "proof.export", allowed, root / "nanoda.json")
        clock.note("nanoda")
        order = ("kind", "statement", "declarations", "axioms")
        lines = ["export=ok", *(f"{key}={found[key]}" for key in order)]
        _verdict([*lines, f"kernel={'ok' if kernel else 'rejected'}"])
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
