"""The only place that runs OpenTofu.

Each run works on a private copy of an infra directory under ~/.relay/cloud, with its own data
directory, so the checkout's own .terraform and state files are never read or written.
"""

import json
import re
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn

INIT_SECONDS = 600
PLAN_SECONDS = 900
APPLY_SECONDS = 2700
QUICK_SECONDS = 120
GRACE_SECONDS = 120
PROVIDER_OVERRIDE = "relay_cloud_provider_override.tf"
BACKEND_OVERRIDE = "relay_cloud_backend_override.tf"
PROGRESS = re.compile(
    r": (Creating|Modifying|Destroying)\.\.\.|: (Creation|Modifications) complete"
)
LEFT_OUT = shutil.ignore_patterns(
    ".terraform", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.tfvars.json", "*override.tf"
)


def provider_override(account: str, stand_in: StandIn | None) -> str:
    lines = [f'  allowed_account_ids = ["{account}"]']
    if stand_in is not None:
        lines += [
            "  s3_use_path_style           = true",
            "  skip_credentials_validation = true",
            "  skip_metadata_api_check     = true",
        ]
    return 'provider "aws" {\n' + "\n".join(lines) + "\n}\n"


def backend_config(bucket: str, region: str, account: str, stand_in: StandIn | None) -> str:
    lines = [
        f'bucket              = "{bucket}"',
        'key                 = "platform/terraform.tfstate"',
        f'region              = "{region}"',
        f'allowed_account_ids = ["{account}"]',
    ]
    if stand_in is not None:
        lines += [
            f'endpoints                   = {{ s3 = "{stand_in.endpoint}", sts = "{stand_in.endpoint}" }}',
            "use_path_style              = true",
            "skip_metadata_api_check     = true",
            "skip_region_validation      = true",
        ]
    return "\n".join(lines) + "\n"


def prepare(source: Path, destination: Path, account: str, stand_in: StandIn | None) -> None:
    """A fresh private copy of an infra directory, pinned to the account."""
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, ignore=LEFT_OUT)
    destination.chmod(0o700)
    (destination / PROVIDER_OVERRIDE).write_text(provider_override(account, stand_in))


def keep_bootstrap(source: Path, destination: Path, account: str, stand_in: StandIn | None) -> None:
    """The bootstrap copy keeps its local state between runs; only its code is refreshed."""
    destination.mkdir(mode=0o700, exist_ok=True)
    for path in source.iterdir():
        if path.is_file() and not LEFT_OUT(str(source), [path.name]):
            shutil.copy2(path, destination / path.name)
    (destination / PROVIDER_OVERRIDE).write_text(provider_override(account, stand_in))


def local_backend(directory: Path) -> None:
    (directory / BACKEND_OVERRIDE).write_text('terraform {\n  backend "local" {}\n}\n')


def _errors(text: str) -> list[str]:
    found = [m.group(1).strip() for m in re.finditer(r"^Error: (.+)$", text, re.MULTILINE)]
    return found[:3]


@dataclass
class Tofu:
    workdir: Path
    data_dir: Path
    env: Mapping[str, str]
    say: Callable[[str], None]

    def _environment(self) -> dict[str, str]:
        return {
            **self.env,
            "TF_DATA_DIR": str(self.data_dir),
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "CHECKPOINT_DISABLE": "1",
        }

    def _failure(self, what: str, text: str) -> CloudError:
        if "Error acquiring the state lock" in text:
            return CloudError(
                f"Another run holds the state lock while I was {what}. If one is still going, "
                "wait for it. If none is, find the lock ID in the state bucket's platform/ "
                "folder, run `tofu force-unlock ID` there, and run me again."
            )
        tail = text.strip().splitlines()
        reasons = "; ".join(_errors(text)) or (tail[-1] if tail else "it printed nothing")
        return CloudError(
            f"OpenTofu failed while {what}: {reasons}. Nothing is lost. "
            "Fix that and run me again, and I'll carry on."
        )

    def _run(self, args: list[str], *, what: str, seconds: int, progress: bool = False) -> str:
        process = subprocess.Popen(
            ["tofu", *args],
            cwd=self.workdir,
            env=self._environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        timed_out = threading.Event()

        def stop() -> None:
            timed_out.set()
            process.send_signal(signal.SIGINT)
            killer = threading.Timer(GRACE_SECONDS, process.kill)
            killer.daemon = True
            killer.start()

        timer = threading.Timer(seconds, stop)
        timer.daemon = True
        timer.start()
        lines: list[str] = []
        try:
            assert process.stdout is not None
            for line in process.stdout:
                lines.append(line)
                if progress and PROGRESS.search(line):
                    self.say(line.strip())
            process.wait()
        except KeyboardInterrupt:
            process.wait(timeout=GRACE_SECONDS)
            raise
        finally:
            timer.cancel()
        text = "".join(lines)
        if timed_out.is_set():
            raise CloudError(
                f"I stopped waiting for OpenTofu after {seconds // 60} minutes while {what}. "
                "Run me again and I'll carry on from where it got to."
            )
        if process.returncode:
            raise self._failure(what, text)
        return text

    def _json(self, args: list[str], *, what: str) -> Any:
        try:
            done = subprocess.run(
                ["tofu", *args],
                cwd=self.workdir,
                env=self._environment(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=QUICK_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise CloudError(
                f"OpenTofu took over two minutes while {what}. Run me again."
            ) from None
        if done.returncode:
            raise self._failure(what, done.stderr or done.stdout)
        return json.loads(done.stdout)

    def init(self, backend_config_file: Path | None = None) -> None:
        args = ["init", "-input=false", "-no-color", "-reconfigure"]
        if backend_config_file is not None:
            args.append(f"-backend-config={backend_config_file}")
        self._run(args, what="setting up OpenTofu", seconds=INIT_SECONDS)

    def plan(self, var_file: Path, out: Path, *, lock: bool, what: str) -> dict[str, Any]:
        args = ["plan", "-input=false", "-no-color", f"-var-file={var_file}", f"-out={out}"]
        if not lock:
            args.append("-lock=false")
        self._run(args, what=what, seconds=PLAN_SECONDS)
        shown = self._json(["show", "-json", str(out)], what="reading the plan")
        return dict(shown)

    def apply(self, plan: Path, *, what: str) -> None:
        self._run(
            ["apply", "-input=false", "-no-color", str(plan)],
            what=what,
            seconds=APPLY_SECONDS,
            progress=True,
        )

    def outputs(self) -> dict[str, Any]:
        """`tofu output -json` as printed: each name maps to {"value": ...}."""
        return dict(self._json(["output", "-json"], what="reading the outputs"))
