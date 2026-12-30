"""The three steps relay runs a proof through, each in its own container.

trust   compiles the trusted file and the trusted copy of each project module it imports, finds the
        theorems the trusted file leaves to prove, and writes them to /relay/out/targets.json and
        the compiled modules under /relay/out/oleans. Nothing of the candidate's is read.
build   compiles /relay/in/Proof.lean, then writes /relay/out/proof.export: the lean4export text
        of the theorems in /relay/in/Targets.json and everything they depend on.
verify  reads /relay/in/proof.export as text only. It exports the same theorems from the compiled
        trusted modules in /relay/in/trusted-oleans, and every constant of the candidate's export
        the trusted environment also has, compares the two, and replays a canonical copy of the
        candidate's export with nanoda. It writes one result per property to
        /relay/out/verdict.txt. No compiled module of the candidate is read.

eval    compiles the trusted file with `#eval` lines appended, after the project modules it imports,
        and leaves the compiler's messages and the lines the evaluations printed in
        /relay/out/eval.txt. Nothing of the candidate's is read, and nothing is exported.

/relay/in/Theorem.txt, when there is one, names a theorem the verify step must find among the
targets; it stops with EXIT_TRUSTED_UNUSABLE when none matches or the name matches several, and
otherwise adds theorem=<the target's full name> to the result. Without the file it adds nothing.

/relay/in/Upstream.json, when there is one, lists the project modules the proof imports, in the order
to compile them. The trust step compiles trusted-<n>.lean as the n-th module, the build step
cand-<n>.lean, each under its own module name in a root of its own. The proof is compiled
under the module name of the trusted file, in a root of its own, so that a private name, which
carries its module's name, is the same on both sides.

/relay/in/Cached.json, when there is one, lists the indices of modules whose compiled file the
controller mounted as /relay/in/cached-<n>.olean. The trust, warm and build steps copy each
beside its module's source and do not compile it; every other module compiles as before.

warm    compiles the trusted copy of each project module in Upstream.json, and nothing else, and
        writes the compiled modules under /relay/out/oleans.

Before it runs any code of the candidate's the build step prints PHASE_LINE, so whatever ends
the container after that is the candidate's doing.

Exit codes: 0 done, 3 the trusted side is not usable, 4 the time budget ran out, 5 the export
could not be made, 6 the export reached the size limit, 7 the proof checker was killed, 8 the
compiler or the exporter was killed by SIGKILL while the container's out-of-memory kill count
rose, which is the memory limit's doing, 20 the proof does not compile. Any other code is a fault
of the image.
"""

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import exportcompare
import exportmodel
import exportreader

EXIT_TRUSTED_UNUSABLE = 3
EXIT_BUDGET_SPENT = 4
EXIT_EXPORT_FAILED = 5
EXIT_EXPORT_TOO_LARGE = 6
EXIT_CHECKER_KILLED = 7
EXIT_COMPILE_KILLED = 8
EXIT_COMPILE_FAILED = 20

OOM_COUNTERS = ("/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory/memory.oom_control")
LEAN = "/usr/local/bin/lean"
EXPORTER = "/usr/local/bin/relay-export"
CHECKER = "/opt/lean/bin/nanoda_bin"
CHECKER_STACK_BYTES = 1024 * 1024 * 1024
TARGETS = "/opt/relay-lean/Targets.lean"
TARGET_LIST = "Targets.json"
OLEANS = "trusted-oleans"
TARGETS_OUT = "targets.json"
OLEANS_OUT = "oleans"
FLAGS = ["-DautoImplicit=false"]
IN, OUT = (
    Path(os.environ.get("RELAY_IN", "/relay/in")),
    Path(os.environ.get("RELAY_OUT", "/relay/out")),
)
MAX_FILE_BYTES = exportmodel.MAX_BYTES
EXPORT_REPORT = "export.log"
EVAL_OUT = "eval.txt"
REPORT_BYTES = 2048
MAX_TARGETS = 64
AWKWARD = (".", "«", "»")
UPSTREAM = "Upstream.json"
CACHED = "Cached.json"
THEOREM = "Theorem.txt"
MAX_UPSTREAM = 64
MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
RESERVED_ROOTS = ("Cand", "Trusted")
MODULE_ROOT, MODULE_LEAF = "Trusted", "Target"
TARGET_MODULE = f"{MODULE_ROOT}.{MODULE_LEAF}"
LIBRARIES = ("/opt/lean-libs", "/opt/lean/lib/lean")
PHASE_LINE = "relay-phase candidate"
TOO_LARGE = {
    "bytes": "too_large",
    "line": "line_too_long",
    "records": "too_many_records",
    "constants": "too_many_constants",
}


class BudgetSpentError(Exception):
    pass


class CheckerKilledError(Exception):
    """The checker was killed by SIGKILL, which is the machine's memory killer's doing and no
    verdict on the proof."""


class CompileKilledError(Exception):
    """Lean or the exporter was killed by SIGKILL while the container's out-of-memory kill count
    rose, which is the memory limit's doing and no verdict on the proof."""


class Budget:
    """The seconds the verify step may use, enforced on Python and on every program it runs."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds
        signal.signal(signal.SIGALRM, self._raise)
        signal.setitimer(signal.ITIMER_REAL, seconds)

    @staticmethod
    def _raise(_number: int, _frame: Any) -> None:
        raise BudgetSpentError

    def remaining(self) -> float:
        return max(self.end - time.monotonic(), 0.0)


def _oom_kills() -> int | None:
    """The container's count of processes the memory limit killed, or None when the cgroup does
    not say."""
    for path in OOM_COUNTERS:
        try:
            for line in Path(path).read_text().splitlines():
                name, _, value = line.partition(" ")
                if name == "oom_kill":
                    return int(value)
        except (OSError, ValueError):
            continue
    return None


def _peak() -> int:
    try:
        return int(Path("/sys/fs/cgroup/memory.peak").read_text())
    except (OSError, ValueError):
        return 0


class _Clock:
    """Each phase's duration, the container's peak memory and this process's, for the log."""

    def __init__(self) -> None:
        self.last = time.monotonic()

    def note(self, label: str, size: int = 0, records: int | None = None) -> None:
        now = time.monotonic()
        mine = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mine = mine >> 20 if sys.platform == "darwin" else mine >> 10
        print(
            f"relay-time {label} {now - self.last:.1f}s peak {_peak() >> 20}MiB "
            f"python {mine}MiB size {size}" + ("" if records is None else f" records {records}"),
            file=sys.stderr,
            flush=True,
        )
        self.last = now


def _limit_files() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))


def _limit_stack() -> None:
    """A fixed stack for the checker, which recurses as deep as the proof does. Docker's default
    differs from host to host, and a proof must get the same verdict on each."""
    hard = resource.getrlimit(resource.RLIMIT_STACK)[1]
    soft = CHECKER_STACK_BYTES if hard == resource.RLIM_INFINITY else min(CHECKER_STACK_BYTES, hard)
    resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))


def _run(
    argv: list[str],
    extra: str = "",
    budget: Budget | None = None,
    **options: Any,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, LEAN_PATH_EXTRA=extra) if extra else dict(os.environ)
    before = _oom_kills()
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        preexec_fn=_limit_files,
        start_new_session=True,
        text=True,
        **options,
    )
    try:
        out, err = process.communicate(timeout=None if budget is None else budget.remaining())
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise BudgetSpentError from None
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    if process.returncode == -signal.SIGKILL and before is not None:
        after = _oom_kills()
        if after is not None and after > before:
            raise CompileKilledError
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def _compile(root: Path, module: str, budget: Budget | None = None, quiet: bool = False) -> bool:
    """Compile `module` under `root`. A quiet compile says nothing: its messages are not the
    candidate's to read."""
    path = module.replace(".", "/")
    argv = [LEAN, *FLAGS, "-R", str(root), "-o", f"{path}.olean", f"{path}.lean"]
    sink = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if quiet else {}
    return _run(argv, str(root), budget, cwd=root, **sink).returncode == 0


def _library_roots() -> set[str]:
    """The first part of every module the image's libraries hold, read from their directories."""
    directories = [*sorted(Path(LIBRARIES[0]).glob("*")), Path(LIBRARIES[1])]
    return {
        entry.name.removesuffix(".olean")
        for directory in directories
        if directory.is_dir()
        for entry in directory.iterdir()
    }


def _modules() -> list[str] | None:
    """The project modules to compile before the proof, in order: none when the controller
    wrote no list, None when what it wrote is not a list of distinct module names."""
    path = IN / UPSTREAM
    if not path.exists():
        return []
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(found, list) or len(found) > MAX_UPSTREAM:
        return None
    for module in found:
        if not isinstance(module, str) or not MODULE.fullmatch(module):
            return None
        if module.split(".")[0].casefold() in {root.casefold() for root in RESERVED_ROOTS}:
            return None
    if len({module.casefold() for module in found}) != len(found):
        return None
    libraries = _library_roots()
    return None if any(module.split(".")[0] in libraries for module in found) else found


def _hits(modules: list[str]) -> set[int] | None:
    """The indices of the modules whose compiled file the controller mounted, none when it
    wrote no list, None when the list is not distinct indices of `modules` or a file is missing."""
    path = IN / CACHED
    if not path.exists():
        return set()
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(found, list) or len(set(map(repr, found))) != len(found):
        return None
    for index in found:
        if type(index) is not int or not 0 <= index < len(modules):
            return None
        if not (IN / f"cached-{index}.olean").is_file():
            return None
    return set(found)


def _place(root: Path, modules: list[str], hits: set[int]) -> bool:
    """Copy the mounted compiled file of each module in `hits` to where `_compile` leaves it."""
    try:
        for index in sorted(hits):
            target = root / f"{modules[index].replace('.', '/')}.olean"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(IN / f"cached-{index}.olean", target)
    except OSError:
        return False
    return True


def _compile_misses(
    root: Path, modules: list[str], hits: set[int], budget: Budget | None, quiet: bool = True
) -> bool:
    """Compile each module not in `hits`, in order."""
    return all(
        _compile(root, module, budget, quiet)
        for index, module in enumerate(modules)
        if index not in hits
    )


def _theorem_parts(text: str) -> list[str] | None:
    """The parts of a theorem name as written in the source, or None when it is not one."""
    parts = text.split(".")
    return parts if all(parts) and "«" not in text and "»" not in text else None


def _theorem_note(names: list[list[str | int]]) -> list[str] | None:
    """The result lines that report the theorem in Theorem.txt: none without the file, and None
    when the file is unusable, or its theorem is not the last parts of exactly one of `names`, or
    of one of them whole. The line holds that target's full name."""
    path = IN / THEOREM
    if not path.exists():
        return []
    try:
        wanted = _theorem_parts(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if wanted is None:
        return None
    full = [[str(part) for part in name] for name in names]
    found = [name for name in full if name[-len(wanted) :] == wanted]
    whole = [name for name in found if name == wanted]
    chosen = whole or found
    return [f"theorem={'.'.join(chosen[0])}"] if len(chosen) == 1 else None


def _lay(root: Path, modules: list[str], prefix: str) -> bool:
    """Copy `<prefix>-<n>.lean` to the file of the n-th module under `root`."""
    try:
        for index, module in enumerate(modules):
            path = root / f"{module.replace('.', '/')}.lean"
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(IN / f"{prefix}-{index}.lean", path)
    except OSError:
        return False
    return True


def _plain(parts: object) -> list[str | int] | None:
    """A name's parts as the trusted side printed them, unless one could be misread."""
    if not isinstance(parts, list) or not parts or len(parts) > exportmodel.MAX_NAME_PARTS:
        return None
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, int | str):
            return None
        if isinstance(part, str) and (not part or any(mark in part for mark in AWKWARD)):
            return None
    return parts


def _targets(root: Path, budget: Budget | None = None) -> list[list[str | int]] | None:
    """The theorems the trusted file proves by sorry, each as its parts, or None when there are
    none, there are too many, or a name could be misread."""
    done = _run(
        [LEAN, "--run", TARGETS, TARGET_MODULE],
        str(root),
        budget,
        cwd=root,
        stdout=subprocess.PIPE,
    )
    if done.returncode != 0:
        return None
    found = []
    for line in done.stdout.splitlines():
        if not line:
            continue
        try:
            parts = _plain(json.loads(line))
        except ValueError:
            return None
        if parts is None:
            return None
        found.append(parts)
    return found if 0 < len(found) <= MAX_TARGETS else None


def _read_targets(path: Path) -> list[list[str | int]] | None:
    """The target names the trust step wrote, or None when the file is not a list of one to
    MAX_TARGETS names."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(found, list) or not 0 < len(found) <= MAX_TARGETS:
        return None
    names = [_plain(parts) for parts in found]
    return None if any(parts is None for parts in names) else names  # type: ignore[return-value]


def _scan(path: Path) -> tuple[bool, bytes]:
    """Whether the exporter's messages hold a panic, and their last REPORT_BYTES bytes."""
    tail = b""
    panicked = False
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            panicked = panicked or b"PANIC" in (tail[-5:] + chunk)
            tail = (tail + chunk)[-REPORT_BYTES:]
    return panicked, tail


def _export(
    root: Path,
    module: str,
    names: list[list[str | int]],
    destination: Path,
    budget: Budget | None = None,
    report: Path | None = None,
) -> bool:
    """Write the export of `names`, those the module has. The exporter reports a fault it
    cannot recover from by panicking and exiting 0, so a panic is a failure too, and so is an
    output that reached the size limit: it may have been cut. A failure leaves the exporter's
    last messages in `report`."""
    listing = root / f"{destination.name}.names"
    listing.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    messages = root / f"{destination.name}.messages"
    with destination.open("wb") as handle, messages.open("wb") as errors:
        done = _run(
            [EXPORTER, module, str(listing)],
            str(root),
            budget,
            cwd=root,
            stdout=handle,
            stderr=errors,
        )
    panicked, tail = _scan(messages)
    made = done.returncode == 0 and not panicked and destination.stat().st_size < MAX_FILE_BYTES
    if report is not None and not made:
        report.write_bytes(tail)
    return made


def _trusted(root: Path, budget: Budget | None = None) -> list[list[str | int]] | None:
    """Lay out the trusted file and the trusted copy of each project module it imports under
    `root`, compile them, and find the targets; None when any of it is unusable."""
    modules = _modules()
    if modules is None or not _lay(root, modules, "trusted"):
        return None
    hits = _hits(modules)
    if hits is None or not _place(root, modules, hits):
        return None
    (root / MODULE_ROOT).mkdir()
    shutil.copyfile(IN / "Trusted.lean", root / MODULE_ROOT / f"{MODULE_LEAF}.lean")
    clock = _Clock()
    if not _compile_misses(root, modules, hits, budget):
        return None
    if not _compile(root, TARGET_MODULE, budget, quiet=True):
        return None
    clock.note("compile-trusted")
    found = _targets(root, budget)
    clock.note("targets")
    return found


def _publish(root: Path, names: list[list[str | int]] | None) -> bool:
    """Write the targets and the compiled trusted modules under `root` to the output. Without
    targets only the project modules are written."""
    modules = _modules()
    if modules is None:
        return False
    try:
        for module in [*modules, *([] if names is None else [TARGET_MODULE])]:
            path = f"{module.replace('.', '/')}.olean"
            target = OUT / OLEANS_OUT / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / path, target)
        if names is not None:
            (OUT / TARGETS_OUT).write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    except OSError:
        return False
    return True


def trust(seconds: int) -> int:
    budget = Budget(max(seconds - max(5, seconds // 10), 1))
    with tempfile.TemporaryDirectory(prefix="trust-") as scratch:
        root = Path(scratch)
        try:
            names = _trusted(root, budget)
            if names is None or not _publish(root, names):
                return EXIT_TRUSTED_UNUSABLE
            _Clock().note("publish")
            return 0
        except BudgetSpentError:
            return EXIT_BUDGET_SPENT
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


def warm(seconds: int) -> int:
    budget = Budget(max(seconds - max(5, seconds // 10), 1))
    with tempfile.TemporaryDirectory(prefix="warm-") as scratch:
        root = Path(scratch)
        try:
            modules = _modules()
            hits = None if modules is None else _hits(modules)
            if modules is None or hits is None or not _lay(root, modules, "trusted"):
                return EXIT_TRUSTED_UNUSABLE
            if not _place(root, modules, hits) or not _compile_misses(root, modules, hits, budget):
                return EXIT_TRUSTED_UNUSABLE
            return 0 if _publish(root, None) else EXIT_TRUSTED_UNUSABLE
        except BudgetSpentError:
            return EXIT_BUDGET_SPENT
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


def evaluate(seconds: int) -> int:
    budget = Budget(max(seconds - max(5, seconds // 10), 1))
    with tempfile.TemporaryDirectory(prefix="eval-") as scratch:
        root = Path(scratch)
        try:
            modules = _modules()
            if modules is None or not _lay(root, modules, "trusted"):
                return EXIT_TRUSTED_UNUSABLE
            (root / MODULE_ROOT).mkdir()
            shutil.copyfile(IN / "Trusted.lean", root / MODULE_ROOT / f"{MODULE_LEAF}.lean")
            if not all(_compile(root, module, budget, quiet=True) for module in modules):
                return EXIT_TRUSTED_UNUSABLE
            target = f"{TARGET_MODULE.replace('.', '/')}.lean"
            with (OUT / EVAL_OUT).open("wb") as handle:
                _run(
                    [LEAN, *FLAGS, "-R", str(root), target],
                    str(root),
                    budget,
                    cwd=root,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                )
            return 0
        except BudgetSpentError:
            return EXIT_BUDGET_SPENT
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


def build() -> int:
    with tempfile.TemporaryDirectory(prefix="build-") as scratch:
        candidate = Path(scratch, "candidate")
        (candidate / MODULE_ROOT).mkdir(parents=True)
        names = _read_targets(IN / TARGET_LIST)
        if names is None:
            return EXIT_TRUSTED_UNUSABLE
        modules = _modules()
        if modules is None or not _lay(candidate, modules, "cand"):
            return EXIT_TRUSTED_UNUSABLE
        hits = _hits(modules)
        if hits is None or not _place(candidate, modules, hits):
            return EXIT_TRUSTED_UNUSABLE
        shutil.copyfile(IN / "Proof.lean", candidate / MODULE_ROOT / f"{MODULE_LEAF}.lean")
        clock = _Clock()
        print(PHASE_LINE, file=sys.stderr, flush=True)
        try:
            for index, module in enumerate([*modules, TARGET_MODULE]):
                if index not in hits and not _compile(candidate, module):
                    return EXIT_COMPILE_FAILED
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        clock.note("compile-candidate")
        try:
            made = _export(
                candidate, TARGET_MODULE, names, OUT / "proof.export", report=OUT / EXPORT_REPORT
            )
            size = (OUT / "proof.export").stat().st_size
            clock.note("export-candidate", size)
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        except OSError:
            return EXIT_EXPORT_FAILED
        if size >= MAX_FILE_BYTES:
            return EXIT_EXPORT_TOO_LARGE
        return 0 if made else EXIT_EXPORT_FAILED


def _nanoda(export: Path, allowed: list[str], config: Path, budget: Budget) -> bool:
    """Whether nanoda accepts `export`. A crash or a refusal says no; running out of time
    raises BudgetSpentError, since a run cut short has judged nothing."""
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
    process = subprocess.Popen(
        [CHECKER, str(config)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=_limit_stack,
        start_new_session=True,
    )
    try:
        status = process.wait(timeout=max(budget.remaining() - 2, 1))
        if status == -signal.SIGKILL:
            raise CheckerKilledError
        return status == 0
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise BudgetSpentError from None


def _verdict(lines: list[str]) -> None:
    (OUT / "verdict.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _candidate_names(candidate: exportreader.Export) -> list[list[str | int]]:
    return [candidate.parts(name) for name in candidate.consts]


def _trusted_reference(
    root: Path,
    names: list[list[str | int]],
    interner: exportmodel.Interner,
    targets: list[int],
    clock: _Clock,
    budget: Budget,
) -> bool:
    """Whether the trusted side exports the targets as closed theorems. Nothing of the
    candidate's has been read yet, so a failure here is the image's."""
    first = root / "targets.export"
    try:
        if not _export(root, TARGET_MODULE, names, first, budget):
            return False
        clock.note("export-targets", first.stat().st_size)
        reference = exportreader.read(str(first), interner)
        exportcompare.check_targets(reference, targets)
    except (exportmodel.ExportError, exportmodel.TrustedSideError, OSError):
        return False
    clock.note("parse-targets")
    return True


def _judge(
    root: Path,
    names: list[list[str | int]],
    allowed: list[str],
    budget: Budget,
    notes: list[str],
) -> int:
    clock = _Clock()
    interner = exportmodel.Interner()
    targets = [exportmodel.intern_name(interner, parts) for parts in names]
    if not _trusted_reference(root, names, interner, targets, clock, budget):
        return EXIT_TRUSTED_UNUSABLE
    canonical = root / "canonical.export"
    try:
        found = _candidate_verdict(
            root, names, interner, targets, allowed, canonical, clock, budget
        )
    except BudgetSpentError:
        raise
    except exportmodel.TooLargeError as error:
        _verdict([f"export={TOO_LARGE[error.what]}", *notes])
        return 0
    except CompileKilledError:
        raise
    except (exportmodel.TrustedSideError, OSError, MemoryError):
        return EXIT_TRUSTED_UNUSABLE
    except Exception:
        _verdict(["export=malformed", *notes])
        return 0
    try:
        kernel = _nanoda(canonical, allowed, root / "nanoda.json", budget)
    except CheckerKilledError:
        return EXIT_CHECKER_KILLED
    clock.note("nanoda")
    order = ("kind", "statement", "declarations", "axioms")
    lines = ["export=ok", *(f"{key}={found[key]}" for key in order)]
    _verdict([*lines, f"kernel={'ok' if kernel else 'rejected'}", *notes])
    return 0


def _candidate_verdict(
    root: Path,
    names: list[list[str | int]],
    interner: exportmodel.Interner,
    targets: list[int],
    allowed: list[str],
    canonical: Path,
    clock: _Clock,
    budget: Budget,
) -> dict[str, str]:
    """The comparison of the candidate's export, read now, with the trusted side's export of
    every constant it names. Raises TooLargeError when that export reached the size limit,
    which the candidate's closure caused, and TrustedSideError when it failed any other way."""
    source = IN / "proof.export"
    candidate = exportreader.read(str(source), interner, canonical=str(canonical))
    clock.note("parse-candidate", source.stat().st_size, candidate.records)
    every = root / "every.export"
    if not _export(root, TARGET_MODULE, [*names, *_candidate_names(candidate)], every, budget):
        if every.exists() and every.stat().st_size >= MAX_FILE_BYTES:
            raise exportmodel.TooLargeError("the trusted export of the closure is too large")
        raise exportmodel.TrustedSideError("the trusted export of the closure failed")
    clock.note("export-reference", every.stat().st_size)
    whole = exportreader.read(str(every), interner)
    clock.note("parse-reference")
    found = exportcompare.compare(whole, candidate, targets, allowed)
    clock.note("compare")
    return found


def verify(seconds: int, allowed: list[str]) -> int:
    budget = Budget(max(seconds - max(5, seconds // 10), 1))
    with tempfile.TemporaryDirectory(prefix="verify-") as scratch:
        root = Path(scratch)
        try:
            names = _read_targets(IN / TARGET_LIST)
            if names is None:
                return EXIT_TRUSTED_UNUSABLE
            try:
                shutil.copytree(IN / OLEANS, root, dirs_exist_ok=True)
            except OSError:
                return EXIT_TRUSTED_UNUSABLE
            notes = _theorem_note(names)
            if notes is None:
                print("relay: the theorem to prove is not one of the targets", file=sys.stderr)
                return EXIT_TRUSTED_UNUSABLE
            return _judge(root, names, allowed, budget, notes)
        except BudgetSpentError:
            return EXIT_BUDGET_SPENT
        except CompileKilledError:
            return EXIT_COMPILE_KILLED
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


def main(argv: list[str]) -> int:
    if argv[:1] == ["trust"] and len(argv) == 2 and argv[1].isdigit():
        return trust(int(argv[1]))
    if argv[:1] == ["warm"] and len(argv) == 2 and argv[1].isdigit():
        return warm(int(argv[1]))
    if argv[:1] == ["eval"] and len(argv) == 2 and argv[1].isdigit():
        return evaluate(int(argv[1]))
    if argv[:1] == ["build"] and len(argv) == 1:
        return build()
    if argv[:1] == ["verify"] and len(argv) >= 2 and argv[1].isdigit():
        return verify(int(argv[1]), argv[2:])
    print(
        "usage: driver.py trust <seconds> | warm <seconds> | eval <seconds> | build"
        " | verify <seconds> <allowed axiom>...",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
