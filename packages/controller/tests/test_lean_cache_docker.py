"""The cache of compiled project modules through the real Lean image: a chain with hits judges as
it does without, a changed file misses, a wrong entry is refused, and no task can write one."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

import pytest
from lean_project_support import A_PROOF, A_STATEMENT, DEFS, HONEST, chain, staged

from relay_controller.check_result import Executed
from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.lean_cache import FAILURES, LeanCache
from relay_controller.lean_container import ENVIRONMENT, LeanContainers, chain_of
from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckOutcome
from relay_domain.environments import LEAN_CORE

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

OTHER_DEFS = DEFS.replace("n + n", "2 * n")
PLANT = '#eval IO.FS.writeFile "/relay/in/cached-0.olean" "planted"\n'
OVERWRITE = "import Lib.A\n\n" + "".join(
    f"#eval show IO Unit from do\n"
    f'  IO.FS.removeFile "Lib/{name}.olean"\n'
    f'  IO.FS.writeFile "Lib/{name}.olean" "planted"\n'
    for name in ("Defs", "A")
)


class Call(TypedDict):
    step: str
    cached: list[int]
    seconds: float


class Recording:
    """The sandbox, saying what each container was given and how long each took."""

    def __init__(self, sandbox: DockerSandbox) -> None:
        self._sandbox = sandbox
        self.calls: list[Call] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sandbox, name)

    def run_finished(self, argv: list[str], tree: Path, **kwargs: Any) -> Finished:
        files = kwargs["files"]
        listed = files.get("Cached.json")
        began = time.perf_counter()
        found = self._sandbox.run_finished(argv, tree, **kwargs)
        self.calls.append(
            {
                "step": argv[3],
                "cached": json.loads(listed.read_text()) if listed else [],
                "seconds": time.perf_counter() - began,
            }
        )
        return found

    def cached(self, step: str) -> list[int]:
        return next(call["cached"] for call in self.calls if call["step"] == step)

    def seconds(self, step: str) -> float:
        return sum(call["seconds"] for call in self.calls if call["step"] == step)

    def steps(self) -> list[str]:
        return [call["step"] for call in self.calls]


@dataclass
class Ran:
    found: dict[str, Executed]
    sandbox: Recording
    plan: Plan
    seconds: float
    logs: dict[str, Path]

    @property
    def outcomes(self) -> list[tuple[Any, str]]:
        return [(item.outcome, item.detail) for item in self.found.values()]

    @property
    def digests(self) -> list[str | None]:
        return [item.digest for item in self.found.values()]


@pytest.fixture(scope="module")
def box(lean_sandboxes: Sandboxes) -> DockerSandbox:
    lean_sandboxes.ready([LEAN_CORE])
    return lean_sandboxes.get(LEAN_CORE)


def run(
    box: DockerSandbox,
    tmp_path: Path,
    cache: LeanCache | None,
    files: dict[str, str] | None = None,
    **kwargs: Any,
) -> Ran:
    plan, checks, tree, target = staged(tmp_path, files or chain(), **kwargs)
    logs = {item.id: tmp_path / f"{item.id}.log" for item in checks}
    sandbox = Recording(box)
    containers = LeanContainers(sandbox, cache)  # type: ignore[arg-type]
    began = time.perf_counter()
    found = containers.run(plan, checks, tree, target, logs)
    seconds = time.perf_counter() - began
    return Ran(found, sandbox, plan, seconds, logs)


def fill(
    box: DockerSandbox,
    tmp_path: Path,
    cache: LeanCache,
    files: dict[str, str] | None = None,
    **kwargs: Any,
) -> int:
    """Put the chain in `cache`, as a run's warm step does."""
    plan, *_ = staged(tmp_path, files or chain(), **kwargs)
    return LeanContainers(Recording(box), cache).warm(plan)  # type: ignore[arg-type]


def keys_of(box: DockerSandbox, ran: Ran) -> list[str]:
    image = box.image_id()
    assert image is not None
    found = chain_of(ran.plan, image, ran.plan.trusted_upstream, box.compile_inputs(ENVIRONMENT))
    assert found is not None
    assert None not in found.keys
    return [key for key in found.keys if key is not None]


def entry_files(cache: LeanCache) -> dict[str, str]:
    return {
        str(path.relative_to(cache.root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((cache.root / "entries").rglob("*"))
        if path.is_file()
    }


def olean_of(cache: LeanCache, key: str) -> Path:
    return next((cache.root / "entries").glob(f"{key}.*")) / "tree" / "module.olean"


def wrong_defs(box: DockerSandbox, tmp_path: Path) -> Path:
    """The compiled file of a Lib.Defs that is not the one the chain pins, which compiles."""
    other = LeanCache(tmp_path / "wrong-source", audit_rate=0.0)
    upstream = [("Lib.Defs", OTHER_DEFS, None), ("Lib.A", A_STATEMENT, "a")]
    files = chain(**{"Lib/Defs.lean": OTHER_DEFS})
    fill(box, tmp_path / "wrong-fill", other, files, upstream=upstream)
    ran = run(box, tmp_path / "wrong-run", other, files, upstream=upstream)
    return olean_of(other, keys_of(box, ran)[0])


@pytest.fixture
def cache(tmp_path: Path) -> LeanCache:
    return LeanCache(tmp_path / "cache", audit_rate=0.0)


def test_a_chain_with_hits_has_the_results_and_digests_of_a_run_without_a_cache(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    plain = run(box, tmp_path / "plain", None)
    cold = run(box, tmp_path / "cold", cache)
    assert fill(box, tmp_path / "fill", cache) == 2
    warm = run(box, tmp_path / "warm", cache)
    assert plain.outcomes == cold.outcomes == warm.outcomes == [(o, d) for o, d in HONEST]
    assert None not in plain.digests
    assert plain.digests == cold.digests == warm.digests
    assert cold.sandbox.cached("trust") == []
    assert warm.sandbox.cached("trust") == [0, 1]
    assert cold.sandbox.cached("build") == []
    assert warm.sandbox.cached("build") == [0]
    print(
        f"trust {plain.sandbox.seconds('trust'):.1f}s no cache, {warm.sandbox.seconds('trust'):.1f}s "
        f"with hits; build {plain.sandbox.seconds('build'):.1f}s, {warm.sandbox.seconds('build'):.1f}s; "
        f"whole run {plain.seconds:.1f}s, {warm.seconds:.1f}s"
    )


def test_a_changed_upstream_file_misses_and_still_judges_as_before(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "first", cache)
    upstream = [("Lib.Defs", OTHER_DEFS, None), ("Lib.A", A_STATEMENT, "a")]
    again = run(
        box, tmp_path / "second", cache, chain(**{"Lib/Defs.lean": OTHER_DEFS}), upstream=upstream
    )
    assert again.outcomes == [(o, d) for o, d in HONEST]
    assert again.sandbox.cached("trust") == []
    assert again.sandbox.cached("build") == []
    plain = run(
        box, tmp_path / "plain", None, chain(**{"Lib/Defs.lean": OTHER_DEFS}), upstream=upstream
    )
    assert plain.digests == again.digests


def test_a_module_the_candidate_may_write_is_never_taken_from_the_cache_by_the_build(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "first", cache)
    proved = chain(**{"Lib/A.lean": A_PROOF + "\ntheorem again : double 2 = 4 := rfl\n"})
    ran = run(box, tmp_path / "second", cache, proved)
    assert ran.sandbox.cached("trust") == [0, 1]
    assert ran.sandbox.cached("build") == [0]


def test_a_damaged_entry_is_refused_and_the_module_compiled_again(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "fill", cache)
    first = run(box, tmp_path / "first", cache)
    defs = olean_of(cache, keys_of(box, first)[0])
    good = defs.read_bytes()
    for path in (defs.parent.parent, defs.parent):
        path.chmod(0o700)
    defs.chmod(0o600)
    defs.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
    ran = run(box, tmp_path / "second", cache)
    assert ran.outcomes == [(o, d) for o, d in HONEST]
    assert ran.sandbox.cached("trust") == []
    assert ran.digests == first.digests
    assert not cache.has(keys_of(box, first)[0])
    assert fill(box, tmp_path / "refill", cache) == 1
    assert olean_of(cache, keys_of(box, first)[0]).read_bytes() == good


def test_an_entry_that_is_whole_but_wrong_is_refused_by_the_compile_and_replaced(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "fill", cache)
    first = run(box, tmp_path / "first", cache)
    defs_key = keys_of(box, first)[0]
    good = olean_of(cache, defs_key).read_bytes()
    garbage = tmp_path / "garbage.olean"
    garbage.write_bytes(b"not an olean file at all")
    cache.discard(defs_key)
    assert cache.store(defs_key, "Lib.Defs", box.image_id() or "", garbage)
    ran = run(box, tmp_path / "second", cache)
    assert ran.outcomes == [(o, d) for o, d in HONEST]
    assert ran.digests == first.digests
    assert ran.sandbox.steps().count("trust") == 2
    assert not any(cache.has(key) for key in keys_of(box, first))
    assert fill(box, tmp_path / "refill", cache) == 2
    assert olean_of(cache, defs_key).read_bytes() == good


def test_a_sampled_audit_finds_a_stored_file_that_a_fresh_compile_does_not_reproduce(
    box: DockerSandbox, tmp_path: Path
) -> None:
    audited = LeanCache(tmp_path / "audited", audit_rate=1.0)
    fill(box, tmp_path / "fill", audited)
    first = run(box, tmp_path / "first", audited)
    second = run(box, tmp_path / "second", audited)
    assert second.sandbox.cached("trust") == [0, 1]
    assert "warm" in second.sandbox.steps()
    assert not (audited.root / FAILURES).exists()
    assert all(audited.has(key) for key in keys_of(box, first))
    key = keys_of(box, first)[0]
    wrong = wrong_defs(box, tmp_path)
    audited.discard(key)
    assert audited.store(key, "Lib.Defs", box.image_id() or "", wrong)
    run(box, tmp_path / "third", audited)
    assert key in (audited.root / FAILURES).read_text()
    assert not any(audited.has(each) for each in keys_of(box, first))


def test_a_proof_cannot_write_the_module_file_it_was_given_or_leave_anything_in_the_cache(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "fill", cache)
    first = run(box, tmp_path / "first", cache)
    before = entry_files(cache)
    proof = chain()["Lib/B.lean"]
    imports = "import Lib.Defs\nimport Lib.A\n"
    assert proof.startswith(imports)
    files = chain(**{"Lib/B.lean": imports + "\n" + PLANT + proof.removeprefix(imports)})
    ran = run(box, tmp_path / "second", cache, files)
    assert ran.sandbox.cached("build") == [0]
    assert ran.found["lean-build"].outcome is CheckOutcome.FAILED
    log = ran.logs["lean-build"].read_text(errors="replace")
    assert re.search("read-only file system", log, re.IGNORECASE), log
    assert entry_files(cache) == before
    again = run(box, tmp_path / "third", cache)
    assert again.outcomes == [(o, d) for o, d in HONEST]
    assert again.digests == first.digests


def test_a_module_that_overwrites_its_imports_while_it_compiles_changes_no_entry_of_theirs(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    clean = LeanCache(tmp_path / "clean", audit_rate=0.0)
    fill(box, tmp_path / "clean-fill", clean)
    upstream = [
        ("Lib.Defs", DEFS, None),
        ("Lib.A", A_STATEMENT, "a"),
        ("Lib.Evil", OVERWRITE, None),
    ]
    files = chain(**{"Lib/Evil.lean": OVERWRITE})
    assert fill(box, tmp_path / "evil-fill", cache, files, upstream=upstream) == 3
    plan, *_ = staged(tmp_path / "plan", chain())
    image = box.image_id()
    assert image is not None
    found = chain_of(plan, image, plan.trusted_upstream, box.compile_inputs(ENVIRONMENT))
    assert found is not None
    for key in found.keys:
        assert key is not None
        assert olean_of(cache, key).read_bytes() == olean_of(clean, key).read_bytes()


def test_an_olean_in_the_candidates_tree_is_read_by_nothing(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    fill(box, tmp_path / "fill", cache)
    first = run(box, tmp_path / "first", cache)
    before = entry_files(cache)
    planted = chain() | {"Lib/Defs.olean": "planted", "Lib/A.olean": "planted", "Defs.olean": "x"}
    ran = run(box, tmp_path / "second", cache, planted)
    assert ran.outcomes == [(o, d) for o, d in HONEST]
    assert ran.digests == first.digests
    assert entry_files(cache) == before


def test_the_warm_step_keeps_the_chain_and_the_next_run_compiles_none_of_it(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    plan, *_ = staged(tmp_path / "plan", chain())
    sandbox = Recording(box)
    began = time.perf_counter()
    assert LeanContainers(sandbox, cache).warm(plan) == 2  # type: ignore[arg-type]
    print(f"warm {time.perf_counter() - began:.1f}s for 2 modules")
    ran = run(box, tmp_path / "run", cache)
    assert ran.outcomes == [(o, d) for o, d in HONEST]
    assert ran.sandbox.cached("trust") == [0, 1]
    assert LeanContainers(Recording(box), cache).warm(plan) == 0  # type: ignore[arg-type]


def test_a_pass_built_on_a_wrong_entry_is_never_the_pass_a_later_honest_run_reuses(
    box: DockerSandbox, tmp_path: Path, cache: LeanCache
) -> None:
    wrong_olean = wrong_defs(box, tmp_path)

    fill(box, tmp_path / "fill", cache)
    honest = run(box, tmp_path / "honest", cache)
    defs_key = keys_of(box, honest)[0]
    assert olean_of(cache, defs_key).read_bytes() != wrong_olean.read_bytes()
    cache.discard(defs_key)
    assert cache.store(defs_key, "Lib.Defs", box.image_id() or "", wrong_olean)
    assert fill(box, tmp_path / "poisoned", cache) == 1

    seen: list[str | None] = []

    def decide(digest: str | None) -> None:
        seen.append(digest)

    plan, checks, tree, target = staged(tmp_path / "wrong", chain())
    logs = {item.id: tmp_path / f"w-{item.id}.log" for item in checks}
    poisoned = Recording(box)
    wrong = LeanContainers(poisoned, cache).run(plan, checks, tree, target, logs, decide)  # type: ignore[arg-type]
    assert poisoned.cached("trust") == [0, 1]
    assert [(item.outcome, item.detail) for item in wrong.values()] == [(o, d) for o, d in HONEST]
    assert seen[0] is not None
    assert seen[0] != honest.digests[0]
    assert [item.digest for item in wrong.values()] != honest.digests
    assert next(item.digest for item in wrong.values()) == seen[0]

    cache.discard(defs_key)
    assert fill(box, tmp_path / "refill", cache) == 2
    asked: list[str | None] = []

    def reuse(digest: str | None) -> dict[str, Executed] | None:
        asked.append(digest)
        return wrong if digest in {item.digest for item in wrong.values()} else None

    plan, checks, tree, target = staged(tmp_path / "later", chain())
    logs = {item.id: tmp_path / f"l-{item.id}.log" for item in checks}
    sandbox = Recording(box)
    later = LeanContainers(sandbox, cache).run(plan, checks, tree, target, logs, reuse)  # type: ignore[arg-type]
    assert asked == [honest.digests[0]]
    assert sandbox.steps().count("trust") == 1
    assert [item.digest for item in later.values()] == honest.digests
