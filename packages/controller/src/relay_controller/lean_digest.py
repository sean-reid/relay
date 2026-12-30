"""One digest of everything a group of Lean checks read.

The containers see only the files the controller stages for them, so the digest is taken over
the bytes the controller read to stage each file, the staged copy itself being what a container
mounts. A file a container is given that was not staged here, or an image whose content id is
unknown, leaves no digest: the digest is complete or it is absent.

The export the verify container reads is derived from the hashed inputs by the recorded build,
and the target list and compiled trusted modules the later containers read are derived from
them by the recorded trust container; none of them is hashed itself.

FORMAT is the version of the encoding and of every controller-side rule that decides a verdict
from what the containers leave; a change to either bumps it. Format 2 hashes the theorem a
challenge names and the file that carries it into the verify container, and requires the
verdict's theorem line exactly when it asked for it; a result recorded under format 1 never
matches a digest of format 2. Format 3 adds the trust container, which compiles the trusted
side once for the build and verify containers, and gives the build container no trusted file. Format 4 refuses a candidate file that raises a
compile limit above its ceiling, or names one outside a `set_option`, before the build container
starts. Format 5 reads a build the driver ended with its compiler killed as out of memory, whether or
not Docker flagged the container. Format 6 reads the same of a target read and of an export in
the build or verify container, which ended with status 3 or 5 before. Format 7 fails a check
when relay-lean-test flags a sorry or axiom in a source the attempt changed and its task may write.
Format 8 follows a CPU limit and a cgroup parent on every container, which can time out a build
that finished before. Format 9 lets the trust and build containers take the compiled file of a
project module from the cache of the controller instead of compiling it, so the oleans the
verify container reads and the build's export can come from one earlier compile. The digest
holds the sha256 of each project module's olean as the verify container reads it, whether it
came from the cache or a compile; the files mounted for the cache are not themselves hashed,
so an honest hit and a fresh compile give one digest and a wrong entry gives another. Format 10
fails a check when a verify driver that finished leaves output that is not accepted, which was
an environment error before. A driver that did not finish, or output that could not be read,
stays a sandbox failure. Format 11 fails a step whose container wrote more to its scratch space
than it may, which ended as the image's fault or not at all before.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckDefinition

FORMAT = 11
DOMAIN = "relay.lean-inputs"
PROOF = "Proof.lean"
TRUSTED = "Trusted.lean"
LISTING = "Upstream.json"
THEOREM = "Theorem.txt"
STEPS = ("trust", "build", "verify")
CACHED = "Cached.json"
CACHED_STEPS = ("trust", "build")


def cached_name(index: int) -> str:
    return f"cached-{index}.olean"


def is_cached(name: str) -> bool:
    """Whether `name` is a file the controller mounts from its cache of compiled modules."""
    return name == CACHED or (name.startswith("cached-") and name.endswith(".olean"))


def candidate_name(index: int) -> str:
    return f"cand-{index}.lean"


def trusted_name(index: int) -> str:
    return f"trusted-{index}.lean"


@dataclass(frozen=True)
class Staged:
    path: Path
    labels: tuple[str, ...]
    sha256: str


@dataclass
class Observed:
    """What the controller gave the containers of one group: each file it staged, with the hash
    of the bytes it wrote, and for each container its command, limits, mounts and image."""

    files: dict[str, Staged] = field(default_factory=dict)
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    unaccounted: bool = False
    oleans: dict[str, str] = field(default_factory=dict)

    def stage(self, name: str, path: Path, data: bytes, *labels: str) -> None:
        staged = Staged(path, labels, hashlib.sha256(data).hexdigest())
        if self.files.setdefault(name, staged) != staged:
            self.unaccounted = True

    def mounted(
        self,
        step: str,
        argv: Sequence[str],
        env: Mapping[str, str],
        seconds: float,
        files: Mapping[str, Path],
        derived: Sequence[str] = (),
    ) -> None:
        """Note the container about to start. A mounted file that was not staged under that name
        and path, other than a `derived` one the previous container wrote, is unaccounted. A
        compiled module taken from the cache is derived from the staged files and the image, so
        it is left out of the record, and is unaccounted in any step but trust and build."""
        cached = {name for name in files if is_cached(name)}
        if cached and step not in CACHED_STEPS:
            self.unaccounted = True
        files = {name: path for name, path in files.items() if name not in cached}
        for name, path in files.items():
            staged = self.files.get(name)
            if name not in derived and (staged is None or staged.path != path):
                self.unaccounted = True
        self.steps[step] = {
            "argv": list(argv),
            "env": dict(sorted(env.items())),
            "seconds": seconds,
            "files": sorted(files),
            "image": None,
        }

    def copy(self) -> "Observed":
        return Observed(
            dict(self.files),
            {step: dict(found) for step, found in self.steps.items()},
            self.unaccounted,
            dict(self.oleans),
        )

    def ran(self, step: str, image: str | None) -> None:
        self.steps[step]["image"] = image


def _complete(observed: Observed, plan: Plan) -> bool:
    upstream = len(plan.challenge.upstream)
    wanted = {PROOF, TRUSTED}
    if upstream:
        wanted |= {
            LISTING,
            *map(candidate_name, range(upstream)),
            *map(trusted_name, range(upstream)),
        }
    if plan.challenge.theorem is not None:
        wanted.add(THEOREM)
    steps = observed.steps
    modules = {item.module for item in plan.challenge.upstream}
    return (
        not observed.unaccounted
        and set(observed.oleans) == modules
        and set(observed.files) == wanted
        and tuple(steps) == STEPS
        and all(steps[step]["image"] for step in STEPS)
    )


def input_digest(
    observed: Observed,
    plan: Plan,
    definitions: Sequence[CheckDefinition],
    settings: Mapping[str, object],
) -> str | None:
    """The sha256 over every input of the verification `observed` describes, or None when any
    is missing. `settings` holds the sandbox's limits and the controller's size limits."""
    if not _complete(observed, plan):
        return None
    payload = {
        "definitions": [item.model_dump(mode="json") for item in definitions],
        "files": {
            name: {"labels": list(item.labels), "sha256": item.sha256}
            for name, item in sorted(observed.files.items())
        },
        "steps": observed.steps,
        "settings": settings,
        "oleans": dict(sorted(observed.oleans.items())),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(f"{DOMAIN}/{FORMAT}\n{body}".encode("ascii")).hexdigest()
