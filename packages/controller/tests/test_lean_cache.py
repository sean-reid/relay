"""The cache of compiled project modules: its keys, its entries, and how the containers use it."""

import contextlib
import dataclasses
import errno
import json
import stat
from pathlib import Path

import pytest
from lean_cache_support import (
    BASE,
    IMAGE,
    MIDDLE,
    MODULES,
    TOP,
    TOP_PROVED,
    Compiling,
    Held,
    held,
    olean_of,
    sha,
)

from relay_controller import lean_cache, lean_container
from relay_controller.check_result import Executed
from relay_controller.container_start import Finished
from relay_controller.lean_cache import LeanCache, module_keys, olean_path, project_imports
from relay_controller.lean_container import ENVIRONMENT, LeanContainers
from relay_domain.acceptance import CheckOutcome

ENV = {"LANG": "C.UTF-8"}
NAMES = list(MODULES)
HASHES = [sha(BASE), sha(MIDDLE), sha(TOP)]
TEXTS = [BASE, MIDDLE, TOP]


def keys(
    image: str = IMAGE,
    environment: dict[str, str] | None = None,
    names: list[str] | None = None,
    hashes: list[str] | None = None,
    texts: list[str] | None = None,
) -> list[str | None]:
    found = names or NAMES
    return module_keys(
        image,
        environment or ENV,
        found,
        hashes or HASHES,
        project_imports(found, texts or TEXTS),
    )


def test_a_key_is_the_same_for_the_same_inputs_and_distinct_per_module() -> None:
    first = keys()
    assert first == keys()
    assert None not in first
    assert len(set(first)) == 3


@pytest.mark.parametrize(
    ("change", "changed"),
    [
        ({"image": "sha256:" + "b" * 64}, [0, 1, 2]),
        ({"environment": {"LANG": "C"}}, [0, 1, 2]),
        ({"environment": {"LANG": "C.UTF-8", "X": "1"}}, [0, 1, 2]),
        ({"names": ["Lib.Base", "Lib.Middle", "Lib.Other"]}, [2]),
        ({"hashes": [sha("x"), sha(MIDDLE), sha(TOP)]}, [0, 1, 2]),
        ({"hashes": [sha(BASE), sha(MIDDLE), sha("x")]}, [2]),
    ],
)
def test_changing_an_input_changes_the_key_of_that_module_and_each_module_importing_it(
    change: dict[str, object], changed: list[int]
) -> None:
    before, after = keys(), keys(**change)  # type: ignore[arg-type]
    assert [i for i in range(3) if before[i] != after[i]] == changed


def test_changing_the_source_of_a_module_changes_every_key_below_it_and_none_above() -> None:
    before = keys()
    after = keys(hashes=[HASHES[0], sha("other"), HASHES[2]])
    assert after[0] == before[0]
    assert after[1] != before[1]
    assert after[2] != before[2]


def test_changing_the_compiler_flags_or_a_limit_ceiling_changes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = keys()
    monkeypatch.setattr(lean_cache, "FLAGS", ("-DautoImplicit=true",))
    assert keys()[0] != before[0]
    monkeypatch.undo()
    monkeypatch.setattr(lean_cache, "CEILINGS", {"maxRecDepth": 1})
    assert keys()[0] != before[0]


def test_the_flags_are_those_the_driver_passes() -> None:
    import driver

    assert list(lean_cache.FLAGS) == driver.FLAGS


def test_a_module_with_an_unreadable_header_or_a_later_import_has_no_key_and_nor_do_its_importers() -> (
    None
):
    broken = keys(texts=[BASE, "\ufeffimport Lib.Base\n", TOP])
    assert broken == [keys()[0], None, None]
    forward = keys(texts=["import Lib.Middle\n", MIDDLE, TOP])
    assert forward == [None, None, None]


@pytest.fixture
def cache(tmp_path: Path) -> LeanCache:
    return LeanCache(tmp_path / "cache", audit_rate=0.0)


@pytest.fixture
def audited(tmp_path: Path) -> LeanCache:
    return LeanCache(tmp_path / "cache", audit_rate=1.0)


def key_of(index: int, image: str = IMAGE) -> str:
    found = keys(image=image)[index]
    assert found is not None
    return found


def olean(tmp_path: Path, data: bytes = b"olean-a") -> Path:
    path = tmp_path / "found.olean"
    path.write_bytes(data)
    return path


def test_an_entry_is_stored_once_and_found_read_only(cache: LeanCache, tmp_path: Path) -> None:
    key = key_of(0)
    assert cache.store(key, "Lib.Base", IMAGE, olean(tmp_path))
    with contextlib.ExitStack() as stack:
        found = cache.hits(stack, [key], [0], tmp_path / "scratch")
        assert found[0].path.read_bytes() == b"olean-a"
        assert found[0].sha256 == sha("olean-a")
        assert found[0].path.is_relative_to(tmp_path / "scratch")
        assert not found[0].path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert cache.sha256(key) == sha("olean-a")


def test_a_damaged_entry_is_refused_and_moved_out_of_the_way(
    cache: LeanCache, tmp_path: Path
) -> None:
    key = key_of(0)
    cache.store(key, "Lib.Base", IMAGE, olean(tmp_path))
    entry = next((cache.root / "entries").glob(f"{key}.*"))
    target = entry / "tree" / "module.olean"
    entry.chmod(0o700)
    (entry / "tree").chmod(0o700)
    target.chmod(0o600)
    target.write_bytes(b"olean-b")
    with contextlib.ExitStack() as stack:
        assert cache.hits(stack, [key], [0], tmp_path / "scratch") == {}
    assert not cache.has(key)


def test_a_file_that_is_a_link_or_too_large_is_not_stored(
    cache: LeanCache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = key_of(0)
    link = tmp_path / "link.olean"
    link.symlink_to(olean(tmp_path))
    assert not cache.store(key, "Lib.Base", IMAGE, link)
    monkeypatch.setattr(lean_cache, "MAX_OLEAN_BYTES", 3)
    assert not cache.store(key, "Lib.Base", IMAGE, olean(tmp_path))
    assert not cache.has(key)


def test_an_entry_that_differs_from_a_fresh_compile_is_evicted_and_reported(
    cache: LeanCache, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    good, wrong = key_of(0), key_of(1)
    cache.store(good, "Lib.Base", IMAGE, olean(tmp_path, b"same"))
    cache.store(wrong, "Lib.Middle", IMAGE, olean(tmp_path, b"stored"))
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "a").write_bytes(b"same")
    (fresh / "b").write_bytes(b"compiled now")
    assert cache.audit({good: fresh / "a", wrong: fresh / "b"}) == [wrong]
    assert cache.has(good)
    assert not cache.has(wrong)
    assert wrong in (cache.root / lean_cache.FAILURES).read_text()
    assert "differs from a fresh compile" in caplog.text


def test_an_image_nothing_runs_any_more_loses_its_entries(cache: LeanCache, tmp_path: Path) -> None:
    now, before = key_of(0), key_of(0, "sha256:" + "c" * 64)
    cache.use_image("lean@4.36.0", "sha256:" + "c" * 64)
    cache.store(before, "Lib.Base", "sha256:" + "c" * 64, olean(tmp_path))
    cache.use_image("lean@4.36.0", IMAGE)
    cache.store(now, "Lib.Base", IMAGE, olean(tmp_path))
    cache.use_image("lean@4.36.1", "sha256:" + "d" * 64)
    cache.use_image("lean@4.36.0", IMAGE)
    assert cache.has(now)
    assert not cache.has(before)


def run(
    task: Held, sandbox: Compiling, cache: LeanCache | None, **kwargs: object
) -> dict[str, Executed]:
    containers = LeanContainers(sandbox, cache)  # type: ignore[arg-type]
    done = containers.run(task.plan, task.checks, task.tree, task.trusted, task.logs, **kwargs)  # type: ignore[arg-type]
    containers.wait()
    return done


def mounted(sandbox: Compiling, step: str) -> dict[str, Path]:
    return next(call["files"] for call in sandbox.all_calls if call["step"] == step)


def listed(sandbox: Compiling, step: str) -> list[int] | None:
    found: list[int] | None = next(
        call["cached"] for call in sandbox.all_calls if call["step"] == step
    )
    return found


def test_a_cold_run_compiles_every_module_and_keeps_each(tmp_path: Path, cache: LeanCache) -> None:
    task, sandbox = held(tmp_path), Compiling()
    done = run(task, sandbox, cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in done.values())
    assert sandbox.compiled == [("trust", NAMES)]
    assert not [name for name in mounted(sandbox, "trust") if name.startswith("cached")]
    for index in range(3):
        assert cache.has(key_of(index))


def test_a_second_run_is_given_each_kept_module_and_compiles_none(
    tmp_path: Path, cache: LeanCache
) -> None:
    run(held(tmp_path / "one"), Compiling(), cache)
    sandbox = Compiling()
    run(held(tmp_path / "two"), sandbox, cache)
    assert sandbox.compiled == [("trust", [])]
    trust = mounted(sandbox, "trust")
    assert listed(sandbox, "trust") == [0, 1, 2]
    call = next(item for item in sandbox.all_calls if item["step"] == "trust")
    assert call["writable"] == []
    for index in range(3):
        name = f"cached-{index}.olean"
        assert not trust[name].is_relative_to(cache.root)
        source = (tmp_path / "two/held" / f"{NAMES[index]}.lean").read_bytes()
        assert call["bytes"][name] == olean_of(source)


def test_a_run_with_hits_has_the_digest_and_results_of_a_run_without(
    tmp_path: Path, cache: LeanCache
) -> None:
    plain = run(held(tmp_path / "plain"), Compiling(), None)
    cold = run(held(tmp_path / "cold"), Compiling(), cache)
    warm = run(held(tmp_path / "warm"), Compiling(), cache)
    assert plain.keys() == cold.keys() == warm.keys()
    for check_id, done in plain.items():
        assert done.digest is not None
        assert done == cold[check_id] == warm[check_id]


def test_the_build_is_given_the_modules_whose_candidate_copy_is_the_trusted_one_and_no_other(
    tmp_path: Path, cache: LeanCache
) -> None:
    sandbox = Compiling()
    run(held(tmp_path), sandbox, cache)
    build = mounted(sandbox, "build")
    assert listed(sandbox, "build") == [0, 1]
    assert sorted(name for name in build if name.startswith("cached-")) == [
        "cached-0.olean",
        "cached-1.olean",
    ]
    assert "cached-2.olean" not in build
    assert "cand-2.lean" in build


def test_a_changed_upstream_file_misses_with_every_module_importing_it(
    tmp_path: Path, cache: LeanCache
) -> None:
    run(held(tmp_path / "one"), Compiling(), cache)
    sandbox = Compiling()
    changed = MIDDLE + "\ndef c : Nat := 3\n"
    task = held(tmp_path / "two", {"Lib.Middle": changed})
    run(task, sandbox, cache)
    assert sandbox.compiled == [("trust", ["Lib.Middle", "Lib.Top"])]
    assert listed(sandbox, "trust") == [0]


def test_a_candidate_that_changes_a_module_it_may_write_gets_no_entry_for_it_or_its_importers(
    tmp_path: Path, cache: LeanCache
) -> None:
    sandbox = Compiling()
    task = held(tmp_path, proof=TOP_PROVED + "\ndef extra : Nat := 1\n")
    run(task, sandbox, cache)
    assert listed(sandbox, "build") == [0, 1]
    (task.tree / "Lib/Middle.lean").write_text(MIDDLE)
    again = Compiling()
    run(held(tmp_path / "two"), again, cache)
    assert listed(again, "build") == [0, 1]


def test_what_the_build_container_leaves_is_never_kept(tmp_path: Path, cache: LeanCache) -> None:
    class Planting(Compiling):
        def run_finished(self, argv, tree, *, files, out, **kwargs):  # type: ignore[no-untyped-def]
            found = super().run_finished(argv, tree, files=files, out=out, **kwargs)
            if argv[3] == "build":
                (out / "oleans").mkdir()
                (out / "oleans/Lib").mkdir()
                (out / "oleans/Lib/Base.olean").write_bytes(b"planted")
                (out / "Base.olean").write_bytes(b"planted")
            return found

    run(held(tmp_path), Planting(), cache)
    with contextlib.ExitStack() as stack:
        found = cache.hits(stack, keys(), [0, 1, 2], tmp_path / "scratch")
        assert all(b"planted" not in hit.path.read_bytes() for hit in found.values())
        assert len(found) == 3


def test_the_trust_container_cannot_name_an_entry_or_leave_a_link(
    tmp_path: Path, cache: LeanCache
) -> None:
    class Hostile(Compiling):
        def run_finished(self, argv, tree, *, files, out, **kwargs):  # type: ignore[no-untyped-def]
            found = super().run_finished(argv, tree, files=files, out=out, **kwargs)
            if argv[3] == "trust":
                (out / "oleans/Lib/Base.olean").unlink()
                (out / "oleans/Lib/Base.olean").symlink_to("/etc/hosts")
                (out / "oleans/Lib/Extra.olean").write_bytes(b"not asked for")
                (out / "oleans/Lib/Big.olean").write_bytes(b"x")
            return found

    run(held(tmp_path), Hostile(), cache)
    assert not cache.has(key_of(0))
    assert cache.has(key_of(1))
    assert cache.has(key_of(2))
    assert len(list((cache.root / "entries").iterdir())) == 2


def test_a_trusted_side_unusable_with_cached_modules_is_tried_again_without_them(
    tmp_path: Path, cache: LeanCache
) -> None:
    class Refusing(Compiling):
        def run_finished(self, argv, tree, *, files, out, **kwargs):  # type: ignore[no-untyped-def]
            if argv[3] == "trust" and "Cached.json" in files:
                self.all_calls.append({"step": "trust", "files": files, "cached": []})
                return Finished(3)
            return super().run_finished(argv, tree, files=files, out=out, **kwargs)

    run(held(tmp_path / "one"), Compiling(), cache)
    sandbox = Refusing()
    done = run(held(tmp_path / "two"), sandbox, cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in done.values())
    assert [call["step"] for call in sandbox.all_calls[:3]] == ["trust", "trust", "build"]
    assert sandbox.compiled == [("trust", NAMES)]
    assert all(cache.has(key_of(index)) for index in range(3))


def test_a_run_without_a_cache_or_an_image_id_mounts_nothing_from_one(tmp_path: Path) -> None:
    sandbox = Compiling(image=None)
    run(held(tmp_path), sandbox, LeanCache(tmp_path / "c"))
    assert not [name for call in sandbox.all_calls for name in call["files"] if "ached" in name]
    assert not list((tmp_path / "c" / "entries").iterdir())


def test_a_cache_that_cannot_be_read_leaves_the_containers_to_compile(
    tmp_path: Path, cache: LeanCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(LeanCache, "hits", broken)
    sandbox = Compiling()
    done = run(held(tmp_path), sandbox, cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in done.values())
    assert sandbox.compiled == [("trust", NAMES)]


def test_a_cached_file_mounted_in_the_verify_step_is_unaccounted() -> None:
    from relay_controller.lean_digest import Observed

    observed = Observed()
    observed.mounted("verify", ["verify"], {}, 1, {"cached-0.olean": Path("x")})
    assert observed.unaccounted


def test_a_hit_is_audited_by_a_fresh_compile_and_a_wrong_entry_is_evicted(
    tmp_path: Path, audited: LeanCache
) -> None:
    cache = audited
    run(held(tmp_path / "one"), Compiling(), cache)
    base = key_of(0)
    cache.discard(base)
    cache.store(base, "Lib.Base", IMAGE, olean(tmp_path, b"whole but wrong"))
    sha_before = cache.sha256(base)
    sandbox = Compiling()
    containers = LeanContainers(sandbox, cache)  # type: ignore[arg-type]
    containers.run(
        (second := held(tmp_path / "two")).plan,
        second.checks,
        second.tree,
        second.trusted,
        second.logs,
    )
    containers.wait()
    assert [step for step, _ in sandbox.compiled] == ["trust", "warm"]
    assert sha_before != cache.sha256(base)
    assert not cache.has(base)


def test_a_sampled_hit_that_matches_leaves_every_entry_in_place(
    tmp_path: Path, audited: LeanCache
) -> None:
    cache = audited
    run(held(tmp_path / "one"), Compiling(), cache)
    sandbox = Compiling()
    run(held(tmp_path / "two"), sandbox, cache)
    assert [step for step, _ in sandbox.compiled] == ["trust", "warm"]
    assert sandbox.compiled[1][1] == NAMES
    assert all(cache.has(key_of(index)) for index in range(3))
    assert not (cache.root / lean_cache.FAILURES).exists()


def test_the_warm_step_keeps_each_module_once_and_a_later_run_compiles_none(
    tmp_path: Path, cache: LeanCache
) -> None:
    task, sandbox = held(tmp_path / "one"), Compiling()
    assert LeanContainers(sandbox, cache).warm(task.plan) == 3  # type: ignore[arg-type]
    assert sandbox.compiled == [("warm", NAMES)]
    assert LeanContainers(sandbox, cache).warm(task.plan) == 0  # type: ignore[arg-type]
    assert len(sandbox.compiled) == 1
    later = Compiling()
    run(held(tmp_path / "two"), later, cache)
    assert later.compiled == [("trust", [])]


def test_the_warm_step_compiles_only_what_is_missing_and_ends_without_a_cache_or_an_image(
    tmp_path: Path, cache: LeanCache
) -> None:
    task = held(tmp_path)
    shorter = dataclasses.replace(task.plan, trusted_upstream=task.plan.trusted_upstream[:2])
    shorter_challenge = task.plan.challenge.model_copy(
        update={"upstream": task.plan.challenge.upstream[:2]}
    )
    shorter = dataclasses.replace(shorter, challenge=shorter_challenge)
    assert LeanContainers(Compiling(), cache).warm(shorter) == 2  # type: ignore[arg-type]
    sandbox = Compiling()
    assert LeanContainers(sandbox, cache).warm(task.plan) == 1  # type: ignore[arg-type]
    assert sandbox.compiled == [("warm", ["Lib.Top"])]
    assert LeanContainers(Compiling(), None).warm(task.plan) == 0  # type: ignore[arg-type]
    assert LeanContainers(Compiling(image=None), cache).warm(task.plan) == 0  # type: ignore[arg-type]


def test_a_trusted_copy_that_is_not_its_pinned_file_is_neither_kept_nor_warmed(
    tmp_path: Path, cache: LeanCache
) -> None:
    task = held(tmp_path)
    task.plan.trusted_upstream[0].write_text(BASE + "-- changed\n")
    sandbox = Compiling()
    assert LeanContainers(sandbox, cache).warm(task.plan) == 0  # type: ignore[arg-type]
    assert sandbox.all_calls == []


def test_the_environment_the_key_covers_is_the_one_the_containers_get() -> None:
    assert ENVIRONMENT == ENV


def test_olean_path_is_where_lean_leaves_a_module() -> None:
    assert olean_path("Lib.Deep.Mod") == "Lib/Deep/Mod.olean"


def test_a_wrong_entry_gives_the_run_another_digest_than_an_honest_compile(
    tmp_path: Path, cache: LeanCache
) -> None:
    honest = run(held(tmp_path / "one"), Compiling(), cache)
    again = run(held(tmp_path / "two"), Compiling(), cache)
    assert honest.keys() == again.keys()
    assert [item.digest for item in honest.values()] == [item.digest for item in again.values()]
    cache.discard(key_of(0))
    cache.store(key_of(0), "Lib.Base", IMAGE, olean(tmp_path, olean_of(b"another compile")))
    wrong = run(held(tmp_path / "three"), Compiling(), cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in wrong.values())
    for check_id, item in honest.items():
        assert item.digest is not None
        assert wrong[check_id].digest != item.digest


def test_the_digest_of_a_run_without_a_cache_holds_the_hash_of_each_module_it_compiled(
    tmp_path: Path, cache: LeanCache
) -> None:
    plain = run(held(tmp_path / "plain"), Compiling(), None)
    cached = run(held(tmp_path / "cached"), Compiling(), cache)
    assert plain["lean-build"].digest == cached["lean-build"].digest is not None


def test_a_prediction_before_the_containers_names_the_hash_of_each_hit_and_none_without_them(
    tmp_path: Path, cache: LeanCache
) -> None:
    seen: list[str | None] = []

    def decide(digest: str | None) -> None:
        seen.append(digest)

    first = run(held(tmp_path / "one"), Compiling(), cache, reuse=decide)
    second = run(held(tmp_path / "two"), Compiling(), cache, reuse=decide)
    assert seen[0] is None
    assert seen[1] == second["lean-build"].digest == first["lean-build"].digest
    cache.discard(key_of(1))
    run(held(tmp_path / "three"), Compiling(), cache, reuse=decide)
    assert seen[2] is None


def test_a_pass_on_a_wrong_entry_is_not_the_pass_a_later_honest_run_predicts(
    tmp_path: Path, cache: LeanCache
) -> None:
    run(held(tmp_path / "one"), Compiling(), cache)
    cache.discard(key_of(0))
    cache.store(key_of(0), "Lib.Base", IMAGE, olean(tmp_path, olean_of(b"another compile")))
    wrong = run(held(tmp_path / "two"), Compiling(), cache)
    cache.discard(key_of(0))
    run(held(tmp_path / "three"), Compiling(), cache)
    asked: list[str | None] = []

    def decide(digest: str | None) -> dict[str, Executed] | None:
        asked.append(digest)
        return wrong if digest == wrong["lean-build"].digest else None

    sandbox = Compiling()
    run(held(tmp_path / "four"), sandbox, cache, reuse=decide)
    assert asked[0] is not None
    assert asked[0] != wrong["lean-build"].digest
    assert "trust" in [call["step"] for call in sandbox.all_calls]


def test_a_container_that_ran_another_image_than_the_keys_name_fills_nothing(
    tmp_path: Path, cache: LeanCache
) -> None:
    sandbox = Compiling()
    sandbox.scripts["trust"].image = "sha256:" + "e" * 64
    run(held(tmp_path), sandbox, cache)
    assert not any(cache.has(key_of(index)) for index in range(3))
    other = Compiling()
    other.image = "sha256:" + "e" * 64
    assert LeanContainers(other, cache).warm(held(tmp_path / "w").plan) == 0  # type: ignore[arg-type]
    assert not any(cache.has(key_of(index)) for index in range(3))


def test_an_image_that_changes_while_a_run_is_going_gets_no_entry_for_the_build(
    tmp_path: Path, cache: LeanCache
) -> None:
    run(held(tmp_path / "one"), Compiling(), cache)

    class Moving(Compiling):
        asked = 0

        def image_id(self) -> str | None:
            self.asked += 1
            return IMAGE if self.asked == 1 else "sha256:" + "f" * 64

    sandbox = Moving()
    done = run(held(tmp_path / "two"), sandbox, cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in done.values())
    assert listed(sandbox, "trust") == [0, 1, 2]
    assert listed(sandbox, "build") is None


def test_the_file_a_container_was_given_is_a_copy_the_cache_cannot_change(
    cache: LeanCache, tmp_path: Path
) -> None:
    key = key_of(0)
    cache.store(key, "Lib.Base", IMAGE, olean(tmp_path))
    with contextlib.ExitStack() as stack:
        found = cache.hits(stack, [key], [0], tmp_path / "scratch")
        cache.discard(key)
        assert not cache.has(key)
        assert found[0].path.read_bytes() == b"olean-a"


def test_a_trusted_side_unusable_with_and_without_cached_modules_keeps_the_entries(
    tmp_path: Path, cache: LeanCache
) -> None:
    class Failing(Compiling):
        def run_finished(self, argv, tree, *, files, out, **kwargs):  # type: ignore[no-untyped-def]
            if argv[3] == "trust":
                self.all_calls.append(
                    {"step": "trust", "files": files, "cached": listed_in(files), "bytes": {}}
                )
                return Finished(3, False, IMAGE)
            return super().run_finished(argv, tree, files=files, out=out, **kwargs)

    def listed_in(files: dict[str, Path]) -> list[int] | None:
        return json.loads(files["Cached.json"].read_text()) if "Cached.json" in files else None

    run(held(tmp_path / "one"), Compiling(), cache)
    before = [cache.sha256(key_of(index)) for index in range(3)]
    sandbox = Failing()
    done = run(held(tmp_path / "two"), sandbox, cache)
    assert [call["step"] for call in sandbox.all_calls] == ["trust", "trust"]
    assert [call["cached"] for call in sandbox.all_calls] == [[0, 1, 2], None]
    assert not any(item.outcome is CheckOutcome.PASSED for item in done.values())
    assert [cache.sha256(key_of(index)) for index in range(3)] == before


def test_an_unusable_trusted_side_replaces_the_entries_it_was_given_once_the_retry_passes(
    tmp_path: Path, cache: LeanCache
) -> None:
    class Refusing(Compiling):
        def run_finished(self, argv, tree, *, files, out, **kwargs):  # type: ignore[no-untyped-def]
            if argv[3] == "trust" and "Cached.json" in files:
                return Finished(3, False, IMAGE)
            return super().run_finished(argv, tree, files=files, out=out, **kwargs)

    run(held(tmp_path / "one"), Compiling(), cache)
    cache.discard(key_of(0))
    cache.store(key_of(0), "Lib.Base", IMAGE, olean(tmp_path, b"wrong but whole"))
    run(held(tmp_path / "two"), Refusing(), cache)
    with contextlib.ExitStack() as stack:
        found = cache.hits(stack, [key_of(0)], [0], tmp_path / "scratch")
        assert found[0].path.read_bytes() == olean_of(BASE.encode())


def test_one_audit_runs_at_a_time_and_waiting_joins_it(cache: LeanCache) -> None:
    import threading

    release, started = threading.Event(), threading.Event()
    ran: list[int] = []

    def slow(number: int) -> None:
        started.set()
        release.wait(5)
        ran.append(number)

    assert cache.start_audit(slow, 1)
    assert started.wait(5)
    assert not cache.start_audit(slow, 2)
    release.set()
    cache.wait()
    assert ran == [1]
    assert cache.start_audit(slow, 3)
    cache.wait()
    assert ran == [1, 3]


def test_an_entry_that_is_gone_when_an_audit_ends_is_a_skip_not_a_difference(
    cache: LeanCache, tmp_path: Path
) -> None:
    key = key_of(0)
    cache.store(key, "Lib.Base", IMAGE, olean(tmp_path, b"stored"))
    fresh = tmp_path / "fresh"
    fresh.write_bytes(b"compiled now")
    cache.discard(key)
    assert cache.audit({key: fresh}) == []
    assert not (cache.root / lean_cache.FAILURES).exists()


def test_two_caches_noting_images_at_once_both_keep_their_environment(tmp_path: Path) -> None:
    import threading

    root = tmp_path / "cache"
    caches = [LeanCache(root), LeanCache(root)]
    threads = [
        threading.Thread(target=caches[number].use_image, args=(f"lean@{number}", f"id-{number}"))
        for number in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert json.loads((root / lean_cache.IMAGES).read_text()) == {
        "lean@0": "id-0",
        "lean@1": "id-1",
    }


def test_a_prune_over_the_cap_removes_the_entry_used_longest_ago_and_never_one_in_use(
    tmp_path: Path,
) -> None:
    small = LeanCache(tmp_path / "small", max_bytes=25)
    stored = []
    for index in range(3):
        key = key_of(index)
        assert small.store(key, NAMES[index], IMAGE, olean(tmp_path, b"0123456789"))
        stored.append(key)
    with contextlib.ExitStack() as stack:
        assert small.hits(stack, [stored[0]], [0], tmp_path / "scratch")
        assert small.prune() == 1
        assert small.has(stored[0])
        assert [small.has(key) for key in stored[1:]].count(True) == 1
    assert small.prune(keep=frozenset(stored)) == 0


def test_a_cache_that_cannot_be_opened_is_none_and_a_full_disk_in_a_fill_is_raised(
    tmp_path: Path, cache: LeanCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the directory goes")
    assert lean_cache.lean_cache_at(blocked / "lean") is None
    assert lean_cache.lean_cache_at(tmp_path / "fine") is not None

    def full(*args: object, **kwargs: object) -> bool:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(LeanCache, "store", full)
    monkeypatch.setattr(lean_container, "host_disk_full", lambda error: True)
    with pytest.raises(OSError, match="No space"):
        run(held(tmp_path / "task"), Compiling(), cache)
    monkeypatch.setattr(lean_container, "host_disk_full", lambda error: False)
    done = run(held(tmp_path / "again"), Compiling(), cache)
    assert all(item.outcome is CheckOutcome.PASSED for item in done.values())
