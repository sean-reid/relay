"""Compiled project modules kept across tasks, each under a key the controller computes.

An entry is the .olean `lean -o` makes for one trusted module. It is written only from what the
trust or warm container left, never from a container that ran a candidate's code, and the
containers mount it read-only, so a task cannot change or add one. Its key covers everything the
compile reads: the image, the compiler's flags and environment, the compile-limit ceilings, the
module's name and source hash, and the keys of the project modules it imports. A candidate's
build takes an entry only for a module whose own key, worked out from the candidate's bytes,
equals the trusted key.
"""

import contextlib
import hashlib
import json
import logging
import os
import random
import shutil
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from relay_controller.deps_cache import MANIFEST, TREE, Cache, describe
from relay_controller.lean_limits import CEILINGS
from relay_domain.lean_imports import HeaderError, header_imports

LOG = logging.getLogger("relay.lean-cache")
FORMAT = 1
DOMAIN = "relay.lean-module"
FLAGS = ("-DautoImplicit=false",)
MODULE_FILE = "module.olean"
MAX_OLEAN_BYTES = 128 << 20
CACHE_BYTES = 4 << 30
AUDIT_RATE = 0.05
FAILURES = "audit-failures.log"
IMAGES = "images.json"


def olean_path(module: str) -> str:
    """Where `lean -o` leaves the compiled file of `module`, relative to its root."""
    return module.replace(".", "/") + ".olean"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def project_imports(modules: Sequence[str], texts: Sequence[str]) -> list[tuple[int, ...] | None]:
    """For each module, the indices of the project modules its header imports, or None when the
    header cannot be read or imports a module that is not an earlier one."""
    index = {module: at for at, module in enumerate(modules)}
    found: list[tuple[int, ...] | None] = []
    for at, text in enumerate(texts):
        try:
            names = header_imports(text)
        except HeaderError:
            found.append(None)
            continue
        wanted = sorted({index[name] for name in names if name in index})
        found.append(None if any(other >= at for other in wanted) else tuple(wanted))
    return found


def module_keys(
    image: str,
    environment: Mapping[str, str],
    modules: Sequence[str],
    hashes: Sequence[str],
    imports: Sequence[tuple[int, ...] | None],
) -> list[str | None]:
    """The key of each module in order, None for one that cannot be cached: its imports are not
    readable, or one of them has no key."""
    keys: list[str | None] = []
    for module, sha256, wanted in zip(modules, hashes, imports, strict=True):
        if wanted is None or any(keys[other] is None for other in wanted):
            keys.append(None)
            continue
        payload = {
            "ceilings": dict(sorted(CEILINGS.items())),
            "environment": dict(sorted(environment.items())),
            "flags": list(FLAGS),
            "image": image,
            "imports": sorted([modules[other], keys[other]] for other in wanted),
            "module": module,
            "sha256": sha256,
        }
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        keys.append(hashlib.sha256(f"{DOMAIN}/{FORMAT}\n{body}".encode("ascii")).hexdigest())
    return keys


class LeanCache:
    """The directory of compiled modules, shared by every run on this machine."""

    def __init__(
        self,
        root: Path,
        max_bytes: int = CACHE_BYTES,
        audit_rate: float = AUDIT_RATE,
        chance: Callable[[], float] = random.random,
    ) -> None:
        self.root = root
        self._cache = Cache(root, max_bytes)
        self._audit_rate = audit_rate
        self._chance = chance
        self._seen: dict[str, str] = {}

    def has(self, key: str) -> bool:
        return any((self.root / "entries").glob(f"{key}.*"))

    def hits(
        self, stack: contextlib.ExitStack, keys: Sequence[str | None], wanted: Sequence[int]
    ) -> dict[int, Path]:
        """The compiled file of each module of `wanted` that has a whole entry. Each entry stays
        in use, which keeps a prune from removing it, until `stack` closes."""
        found: dict[int, Path] = {}
        for index in wanted:
            key = keys[index]
            if key is None or not self.has(key):
                continue
            manifest = stack.enter_context(self._cache.using(key))
            if manifest is not None:
                found[index] = self._cache.entry(key) / TREE / MODULE_FILE
        return found

    def store(self, key: str, module: str, image: str, olean: Path) -> bool:
        """Keep `olean`, a file the trust or warm container left, as the entry for `key`. Refused
        when it is not a regular file that is not a link, or is over the size cap."""
        info = olean.lstat()
        if not olean.is_file() or olean.is_symlink() or info.st_size > MAX_OLEAN_BYTES:
            return False
        with self._cache.building(key) as work:
            if self._cache.read(key) is not None:
                return True
            tree = work / TREE
            tree.mkdir()
            shutil.copyfile(olean, tree / MODULE_FILE)
            found = describe(tree)
            digest = sha256_of(tree / MODULE_FILE)
            manifest = {
                "bytes": info.st_size,
                "files": found,
                "image": image,
                "module": module,
                "sha256": digest,
            }
            self._cache.commit(key, work, manifest)
        return True

    def sha256(self, key: str) -> str | None:
        """The hash of the entry for `key` as it was committed, None when there is none."""
        try:
            found = json.loads((self._cache.entry(key) / MANIFEST).read_text("utf-8"))
            return str(found["sha256"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def discard(self, key: str) -> None:
        """Take the entry for `key` out of use; a run that has it mounted keeps it until it ends."""
        self._cache.discard(key)

    def prune(self, keep: frozenset[str] = frozenset()) -> int:
        return self._cache.prune(keep)

    def sampled(self) -> bool:
        """Whether this hit is one to audit."""
        return self._chance() < self._audit_rate

    def audit(self, fresh: Mapping[str, Path]) -> list[str]:
        """Compare each file of `fresh`, keyed by entry key and compiled now from the same source,
        with its entry. An entry that differs is evicted and reported, and the keys are returned."""
        wrong: list[str] = []
        for key, path in fresh.items():
            kept = self.sha256(key)
            if kept is None:
                continue
            if self._cache.read(key) is None or sha256_of(path) != kept:
                wrong.append(key)
                self._cache.discard(key)
        if wrong:
            line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {' '.join(wrong)}\n"
            LOG.critical(
                "a cached compiled module differs from a fresh compile of the same source: %s",
                " ".join(key[:12] for key in wrong),
            )
            with contextlib.suppress(OSError), (self.root / FAILURES).open("a") as handle:
                handle.write(line)
        return wrong

    def use_image(self, environment: str, image: str) -> None:
        """Note the image `environment` runs now, and evict every entry made under an image no
        environment runs any more: its keys cannot be asked for again."""
        if self._seen.get(environment) == image:
            return
        path = self.root / IMAGES
        try:
            known: dict[str, Any] = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            known = {}
        known = {**known, environment: image} if isinstance(known, dict) else {environment: image}
        scratch = path.with_suffix(f".{uuid.uuid4().hex[:6]}")
        scratch.write_text(json.dumps(known, sort_keys=True), encoding="utf-8")
        os.replace(scratch, path)
        self._seen[environment] = image
        live = set(known.values())
        for entry in sorted((self.root / "entries").iterdir()):
            try:
                made = json.loads((entry / MANIFEST).read_text("utf-8")).get("image")
            except (OSError, ValueError, AttributeError):
                continue
            if made not in live:
                self._cache.discard(entry.name.split(".")[0])
        self._cache.prune()
