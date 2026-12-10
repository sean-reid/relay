"""A Sandbox that runs the process on this machine, for tests. It enforces no isolation."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_worker.sandbox import IN_DIR, OUT_DIR, TOKEN_FILE


def _copy(source: Path, target: Path) -> None:
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if ".git" in relative.parts or path.is_symlink():
            continue
        if path.is_dir():
            (target / relative).mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target / relative)


def _sync_back(work: Path, tree: Path) -> None:
    found = {p.relative_to(work) for p in work.rglob("*") if p.is_file() and not p.is_symlink()}
    for path in sorted(tree.rglob("*"), reverse=True):
        relative = path.relative_to(tree)
        if ".git" in relative.parts or path.is_dir():
            continue
        if path.is_file() and relative not in found:
            path.unlink()
    for relative in found:
        (tree / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work / relative, tree / relative)


class LocalSandbox:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        files: Mapping[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> int | None:
        with tempfile.TemporaryDirectory(prefix="relay-local-sandbox-") as scratch:
            root = Path(scratch)
            work, inbox, home = root / "work", root / "in", root / "home"
            for directory in (work, inbox, home):
                directory.mkdir()
            _copy(tree, work)
            for name, source in files.items():
                shutil.copy2(source, inbox / name)
            process_env = {
                **env,
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "RELAY_IN": str(inbox),
                "RELAY_OUT": str(out),
                "RELAY_UNISOLATED_CLI": "1",
            }
            if gateway_port is not None:
                process_env["RELAY_GATEWAY_URL"] = f"http://127.0.0.1:{gateway_port}"
            command = [self._local(arg, inbox, out) for arg in argv]
            self.calls.append(
                {
                    "argv": list(argv),
                    "env": process_env,
                    "files": dict(files),
                    "token": (out / TOKEN_FILE).read_text(),
                }
            )
            with log.open("wb") as sink:
                process = subprocess.Popen(
                    command,
                    cwd=work,
                    env=process_env,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    status: int | None = process.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    status = None
            _sync_back(work, tree)
            return status

    @staticmethod
    def _local(arg: str, inbox: Path, out: Path) -> str:
        if arg == "python":
            return sys.executable
        return arg.replace(IN_DIR, str(inbox)).replace(OUT_DIR, str(out))
