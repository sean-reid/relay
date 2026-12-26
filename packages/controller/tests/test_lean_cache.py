"""The cache of compiled project modules: its keys, its entries, and how the containers use it."""

import contextlib
import dataclasses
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

from relay_controller import lean_cache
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
        found = cache.hits(stack, [key], [0])
        assert found[0].read_bytes() == b"olean-a"
        assert not found[0].stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
        assert not found[0].parent.stat().st_mode & stat.S_IWUSR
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
        assert cache.hits(stack, [key], [0]) == {}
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
    for index in range(3):
        assert trust[f"cached-{index}.olean"].is_relative_to(cache.root / "entries")
        assert trust[f"cached-{index}.olean"].read_bytes() == olean_of(
            (tmp_path / "two/held" / f"{NAMES[index]}.lean").read_bytes()
        )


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
        found = cache.hits(stack, keys(), [0, 1, 2])
        assert all(b"planted" not in path.read_bytes() for path in found.values())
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
    entry = next((cache.root / "entries").glob(f"{base}.*"))
    (entry / "tree").chmod(0o700)
    sha_before = cache.sha256(base)
    manifest = json.loads((entry / "manifest.json").read_text())
    manifest["sha256"] = sha("some other compile")
    (entry / "manifest.json").write_text(json.dumps(manifest))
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
