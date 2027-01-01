"""The only place that runs OpenTofu.

Each run works on a private copy of an infra directory under ~/.relay/cloud, with its own data
directory, so the source's own .terraform and state files are never read or written.
"""

import json
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import sentences, supervise
from relay_cloud.errors import AliasInUseError, CloudError, Terminated
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.supervise import HALF_MADE

INIT_SECONDS = 600
PLAN_SECONDS = 900
APPLY_SECONDS = 2700
QUICK_SECONDS = 120
COLLISION = re.compile(
    r"already exists|AlreadyExists|ResourceInUse|BucketAlreadyOwnedByYou|ConflictException",
    re.IGNORECASE,
)
PROVIDER_OVERRIDE = "relay_cloud_provider_override.tf"
BACKEND_OVERRIDE = "relay_cloud_backend_override.tf"
PROGRESS = re.compile(
    r": (Creating|Modifying|Destroying)\.\.\.|: (Creation|Modifications|Destruction) complete"
)


def provider_override(
    account: str,
    stand_in: StandIn | None,
    aliases: tuple[str, ...] = (),
    regions: Mapping[str, str] | None = None,
) -> str:
    """The account pin for every aws provider block. With `regions`, which maps an alias (the
    empty string for the default provider) to its region, each block names its region too, for a
    configuration that has no provider blocks of its own."""
    lines = [f'  allowed_account_ids = ["{account}"]']
    if stand_in is not None:
        lines += [
            "  s3_use_path_style           = true",
            "  skip_credentials_validation = true",
            "  skip_metadata_api_check     = true",
            "  max_retries                 = 2",
        ]

    def block(alias: str) -> str:
        head = f'  alias = "{alias}"\n' if alias else ""
        where = f'  region = "{regions[alias]}"\n' if regions is not None else ""
        return 'provider "aws" {\n' + head + where + "\n".join(lines) + "\n}\n"

    return "\n".join(block(alias) for alias in ("", *aliases))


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
            f"{sentences.here(start=True)} is not one I know how to install."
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


def _copy_tracked(source: Source, relative: str, destination: Path) -> None:
    for path in source.files(relative):
        target = destination / path.relative_to(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source.root / path, target)


def _pin(destination: Path, account: str, stand_in: StandIn | None) -> None:
    text = provider_override(account, stand_in, _aliases(destination))
    (destination / PROVIDER_OVERRIDE).write_text(text)


def prepare(
    source: Source,
    relative: str,
    destination: Path,
    account: str,
    stand_in: StandIn | None,
    modules: tuple[str, ...] = (),
) -> None:
    """A fresh private copy of an infra directory's tracked files, pinned to the account. Each
    module it calls is copied beside it, under the module's own directory name."""
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(mode=0o700, parents=True)
    _copy_tracked(source, relative, destination)
    for module in modules:
        beside = destination.parent / Path(module).name
        if beside.exists():
            shutil.rmtree(beside)
        beside.mkdir(mode=0o700)
        _copy_tracked(source, module, beside)
    _pin(destination, account, stand_in)


def keep_bootstrap(
    source: Source, relative: str, destination: Path, account: str, stand_in: StandIn | None
) -> None:
    """The bootstrap copy keeps its local state between runs; only its code is refreshed."""
    destination.mkdir(mode=0o700, exist_ok=True)
    for old in destination.glob("*.tf"):
        old.unlink()
    _copy_tracked(source, relative, destination)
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
    hook: Callable[[str], None] | None = None
    popen: Callable[..., Any] = subprocess.Popen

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

    def _failure(self, what: str, text: str, *, mode: str = "make") -> CloudError:
        if "Error acquiring the state lock" in text:
            return CloudError(
                f"Another run holds the state lock while I was {what}. If one is still going, "
                f"wait for it. If none is, release the lock with:\n  {self._unlock_command(text)}\n"
                "and run me again."
            )
        tail = text.strip().splitlines()
        reasons = "; ".join(_errors(text)) or (tail[-1] if tail else "it printed nothing")
        if mode == "make" and "CNAMEAlreadyExists" in text:
            return AliasInUseError(
                f"OpenTofu failed while {what}: {reasons}. Whatever it already created stays. "
                f"{HALF_MADE} Point the CNAME for the host name at the dashboard's CloudFront "
                "address, then run me again."
            )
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
        if mode == "read":
            return CloudError(
                f"OpenTofu failed while {what}: {reasons}.{hint} This step changes nothing. Fix "
                "the cause and run me again."
            )
        if mode == "remove":
            return CloudError(
                f"OpenTofu failed while {what}: {reasons}.{hint} Whatever it already removed is "
                "gone, and the state records that. Fix the cause and run me again; I'll plan "
                "what is left."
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
        mode: str = "make",
    ) -> str:
        """Runs tofu to its own end. Only a step that changes nothing may be stopped, and none is
        ever killed except when it has run far past its time."""
        done = supervise.run(
            ["tofu", *args],
            cwd=self.workdir,
            env=self._environment(),
            seconds=seconds,
            safe_to_stop=safe_to_stop,
            say=self.say,
            progress=(lambda line: bool(PROGRESS.search(line))) if progress else None,
            hook=self.hook,
            popen=self.popen,
            removing=mode == "remove",
        )
        if done.asked:
            raise Terminated(done.asked[0])
        if done.interrupts:
            raise KeyboardInterrupt
        if done.timed_out:
            raise CloudError(
                f"I stopped waiting for OpenTofu after {seconds // 60} minutes while {what}. "
                "Run me again and I'll carry on from where it got to."
            )
        if done.returncode:
            raise self._failure(what, done.text, mode=mode)
        return done.text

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

    def plan(
        self,
        var_file: Path,
        out: Path,
        *,
        lock: bool,
        what: str,
        replace: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        args = ["plan", "-input=false", "-no-color", f"-var-file={var_file}", f"-out={out}"]
        args += [f"-replace={address}" for address in replace]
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

    def destroy_plan(self, out: Path, *, what: str) -> dict[str, Any]:
        """The plan that deletes everything the state holds, as `tofu show -json` prints it."""
        args = ["plan", "-destroy", "-input=false", "-no-color", f"-out={out}"]
        self._run(args, what=what, seconds=PLAN_SECONDS, mode="read")
        return dict(self._json(["show", "-json", str(out)], what="reading the plan"))

    def destroy(self, plan: Path, *, what: str) -> None:
        self._run(
            ["apply", "-input=false", "-no-color", str(plan)],
            what=what,
            seconds=APPLY_SECONDS,
            progress=True,
            safe_to_stop=False,
            mode="remove",
        )

    def untaint(self, address: str) -> None:
        self._run(
            ["untaint", "-no-color", address],
            what=f"finishing {address}",
            seconds=QUICK_SECONDS,
            safe_to_stop=False,
        )

    def outputs(self) -> dict[str, Any]:
        """`tofu output -json` as printed: each name maps to {"value": ...}."""
        return dict(self._json(["output", "-json"], what="reading the outputs"))
