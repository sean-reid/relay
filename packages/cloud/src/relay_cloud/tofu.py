"""The only place that runs OpenTofu.

Each run works on a private copy of an infra directory under ~/.relay/cloud, with its own data
directory, so the checkout's own .terraform and state files are never read or written.
"""

import json
import re
import shlex
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import checkout
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.standin import StandIn

INIT_SECONDS = 600
PLAN_SECONDS = 900
APPLY_SECONDS = 2700
QUICK_SECONDS = 120
TIMEOUT_GRACE_SECONDS = 1800
HALF_MADE = (
    "The next run finishes what OpenTofu recorded as half made. A function, table, role, user "
    "pool, API or dashboard distribution that it made and did not record, the next run stops "
    "and names. Anything else that was made and not recorded is missed, and may be made again."
)
WAIT_FOR_APPLY = (
    "Stopping an apply halfway is not safe, so I'm letting it finish first. That takes a few "
    "minutes, and a CloudFront distribution up to 15 minutes. I'll stop as soon as it is done. "
    "Press Ctrl-C again to stop it now; that can leave a resource half made. " + HALF_MADE
)
STOP_APPLY = "Stopping OpenTofu now. Press Ctrl-C once more to force it."
STOP_STEP = "Stopping OpenTofu. This step changes nothing in AWS. Press Ctrl-C again to force it."
FORCING = "Forcing OpenTofu to stop. It can leave a resource out of the state."
HOLD_APPLY = (
    "{reason}. Stopping an apply halfway is not safe, so I'm letting it finish and save its "
    "state first, and then I'll stop."
)
STOP_ON_SIGNAL = "{reason}. Stopping OpenTofu. This step changes nothing in AWS."
REASONS = {
    signal.SIGHUP: "The terminal closed",
    signal.SIGTERM: "I was asked to stop",
}
COLLISION = re.compile(
    r"already exists|AlreadyExists|ResourceInUse|BucketAlreadyOwnedByYou|ConflictException",
    re.IGNORECASE,
)
PROVIDER_OVERRIDE = "relay_cloud_provider_override.tf"
BACKEND_OVERRIDE = "relay_cloud_backend_override.tf"
PROGRESS = re.compile(
    r": (Creating|Modifying|Destroying)\.\.\.|: (Creation|Modifications) complete"
)


def provider_override(account: str, stand_in: StandIn | None, aliases: tuple[str, ...] = ()) -> str:
    lines = [f'  allowed_account_ids = ["{account}"]']
    if stand_in is not None:
        lines += [
            "  s3_use_path_style           = true",
            "  skip_credentials_validation = true",
            "  skip_metadata_api_check     = true",
            "  max_retries                 = 2",
        ]
    body = "\n".join(lines) + "\n}\n"
    blocks = ['provider "aws" {\n' + body]
    blocks += [f'provider "aws" {{\n  alias = "{alias}"\n' + body for alias in aliases]
    return "\n".join(blocks)


def _blocks(text: str) -> list[str]:
    """The bodies of every provider "aws" block, found by matching braces."""
    bodies = []
    for opening in re.finditer(r'^\s*provider\s+"aws"\s*\{', text, re.MULTILINE):
        depth, index = 1, opening.end()
        while depth and index < len(text):
            depth += {"{": 1, "}": -1}.get(text[index], 0)
            index += 1
        bodies.append(text[opening.end() : index - 1])
    return bodies


def _aliases(directory: Path) -> tuple[str, ...]:
    """The aliases of the aws providers a directory declares. Every block must be either the
    one default or carry a literal alias, so that each one gets pinned to the account."""
    aliases: list[str] = []
    defaults = 0
    declared = 0
    for path in sorted(directory.glob("*.tf")):
        text = path.read_text()
        declared += len(re.findall(r'provider\s+"aws"', text))
        for body in _blocks(text):
            match = re.search(r'^\s*alias\s*=\s*"([^"]+)"\s*$', body, re.MULTILINE)
            if match:
                aliases.append(match.group(1))
            elif re.search(r"\balias\b", body):
                raise CloudError(
                    f"{path.name} has an AWS provider with an alias I can't read, so I can't pin "
                    "it to the account. I changed nothing."
                )
            else:
                defaults += 1
    if defaults > 1 or declared != defaults + len(aliases):
        raise CloudError(
            "infra declares an AWS provider I can't pin to the account. I changed nothing. "
            "This checkout is not one I know how to install."
        )
    return tuple(aliases)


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


def _copy_tracked(root: Path, relative: str, destination: Path) -> None:
    for path in checkout.tracked(root, relative):
        target = destination / path.relative_to(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / path, target)


def _pin(destination: Path, account: str, stand_in: StandIn | None) -> None:
    text = provider_override(account, stand_in, _aliases(destination))
    (destination / PROVIDER_OVERRIDE).write_text(text)


def prepare(
    root: Path, relative: str, destination: Path, account: str, stand_in: StandIn | None
) -> None:
    """A fresh private copy of an infra directory's tracked files, pinned to the account."""
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(mode=0o700, parents=True)
    _copy_tracked(root, relative, destination)
    _pin(destination, account, stand_in)


def keep_bootstrap(
    root: Path, relative: str, destination: Path, account: str, stand_in: StandIn | None
) -> None:
    """The bootstrap copy keeps its local state between runs; only its code is refreshed."""
    destination.mkdir(mode=0o700, exist_ok=True)
    for old in destination.glob("*.tf"):
        old.unlink()
    _copy_tracked(root, relative, destination)
    _pin(destination, account, stand_in)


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

    def _unlock_command(self, text: str) -> str:
        found = re.search(r"^\s*ID:\s+(\S+)", text, re.MULTILINE)
        lock = found.group(1) if found else "LOCK_ID"
        parts = [f"TF_DATA_DIR={shlex.quote(str(self.data_dir))}"]
        for name in ("AWS_PROFILE", "AWS_REGION"):
            if name in self.env:
                parts.append(f"{name}={shlex.quote(self.env[name])}")
        parts.append(f"tofu -chdir={shlex.quote(str(self.workdir))} force-unlock {lock}")
        return " ".join(parts)

    def _failure(self, what: str, text: str) -> CloudError:
        if "Error acquiring the state lock" in text:
            return CloudError(
                f"Another run holds the state lock while I was {what}. If one is still going, "
                f"wait for it. If none is, release the lock with:\n  {self._unlock_command(text)}\n"
                "and run me again."
            )
        tail = text.strip().splitlines()
        reasons = "; ".join(_errors(text)) or (tail[-1] if tail else "it printed nothing")
        if COLLISION.search(reasons):
            return CloudError(
                f"OpenTofu stopped because something it was creating already exists: {reasons}. "
                "A run of this command that was stopped before OpenTofu recorded what it made "
                "leaves exactly this behind, but it can also be something else that uses the "
                "name. I don't adopt or delete anything. If it is left from a stopped run and "
                "holds nothing you need, delete it yourself, in the AWS console or CLI, and run "
                "me again."
            )
        hint = ""
        if "must be verified" in text or "verify your account" in text.lower():
            hint = (
                " AWS has not yet verified this account for CloudFront, which new accounts "
                "often wait on. Ask AWS Support to enable it, then run me again."
            )
        return CloudError(
            f"OpenTofu failed while {what}: {reasons}.{hint} Whatever it already created "
            f"stays. {HALF_MADE} Fix the cause and run me again."
        )

    def _run(
        self,
        args: list[str],
        *,
        what: str,
        seconds: int,
        progress: bool = False,
        safe_to_stop: bool = True,
    ) -> str:
        process: subprocess.Popen[str] | None = None
        previous: dict[signal.Signals, Any] = {}
        try:
            process = subprocess.Popen(
                ["tofu", *args],
                cwd=self.workdir,
                env=self._environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            return self._watch(process, previous, args, what, seconds, progress, safe_to_stop)
        except BaseException:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            raise
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)

    def _watch(
        self,
        process: "subprocess.Popen[str]",
        previous: dict[signal.Signals, Any],
        args: list[str],
        what: str,
        seconds: int,
        progress: bool,
        safe_to_stop: bool,
    ) -> str:
        timed_out = threading.Event()
        asked: list[int] = []

        def stop() -> None:
            timed_out.set()
            process.send_signal(signal.SIGINT)
            killer = threading.Timer(TIMEOUT_GRACE_SECONDS, process.kill)
            killer.daemon = True
            killer.start()

        def on_signal(number: int, _frame: Any) -> None:
            """A closed terminal or a SIGTERM. It is not a Ctrl-C, so it never forces OpenTofu."""
            reason = REASONS.get(signal.Signals(number), "I was asked to stop")
            asked.append(number)
            if safe_to_stop and len(asked) == 1:
                self.say(STOP_ON_SIGNAL.format(reason=reason))
                process.send_signal(signal.SIGINT)
            elif not safe_to_stop and len(asked) == 1:
                self.say(HOLD_APPLY.format(reason=reason))

        try:
            for number in REASONS:
                previous[number] = signal.signal(number, on_signal)
        except ValueError:
            previous.clear()
        timer = threading.Timer(seconds, stop)
        timer.daemon = True
        timer.start()
        lines: list[str] = []
        interrupts = 0
        assert process.stdout is not None
        try:
            while True:
                try:
                    for line in process.stdout:
                        lines.append(line)
                        if progress and PROGRESS.search(line):
                            self.say(line.strip())
                    process.wait()
                    break
                except KeyboardInterrupt:
                    interrupts += 1
                    signals = interrupts if safe_to_stop else interrupts - 1
                    if signals == 0:
                        self.say(WAIT_FOR_APPLY)
                        continue
                    timer.cancel()
                    if signals == 1:
                        self.say(STOP_STEP if safe_to_stop else STOP_APPLY)
                    else:
                        self.say(FORCING)
                    process.send_signal(signal.SIGINT)
        finally:
            timer.cancel()
        if asked:
            raise Terminated(asked[0])
        if interrupts:
            raise KeyboardInterrupt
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
            safe_to_stop=False,
        )

    def untaint(self, address: str) -> None:
        self._run(
            ["untaint", "-no-color", address], what=f"finishing {address}", seconds=QUICK_SECONDS
        )

    def outputs(self) -> dict[str, Any]:
        """`tofu output -json` as printed: each name maps to {"value": ...}."""
        return dict(self._json(["output", "-json"], what="reading the outputs"))
