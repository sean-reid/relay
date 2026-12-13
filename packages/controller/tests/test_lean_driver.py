"""The container driver's own decisions, run in this process with the Lean programs replaced."""

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from lean_driver_support import driver as driver
from lean_driver_support import give_targets

from relay_controller import lean_steps

REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"


def checker(tmp_path: Path, body: str, name: str = "checker.sh") -> str:
    path = tmp_path / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def test_the_drivers_exit_codes_are_the_ones_the_controller_reads(driver: Any) -> None:
    assert driver.EXIT_TRUSTED_UNUSABLE == lean_steps.EXIT_TRUSTED_UNUSABLE
    assert driver.EXIT_BUDGET_SPENT == lean_steps.EXIT_BUDGET_SPENT
    assert driver.EXIT_EXPORT_FAILED == lean_steps.EXIT_EXPORT_FAILED
    assert driver.EXIT_COMPILE_FAILED == lean_steps.EXIT_COMPILE_FAILED
    assert driver.EXIT_CHECKER_KILLED == lean_steps.EXIT_CHECKER_KILLED
    assert driver.EXIT_COMPILE_KILLED == lean_steps.EXIT_COMPILE_KILLED


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("exit 0", True),
        ("exit 1", False),
        ("exit 101", False),
        ("kill -SEGV $$", False),
    ],
)
def test_the_checker_is_believed_only_when_it_exits_cleanly(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, accepted: bool
) -> None:
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, body))
    budget = driver.Budget(30)
    assert driver._nanoda(tmp_path / "x.export", [], tmp_path / "n.json", budget) is accepted


def test_a_checker_killed_by_sigkill_is_the_machines_doing_and_no_verdict_of_the_proof(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, "kill -KILL $$"))
    with pytest.raises(driver.CheckerKilledError):
        driver._nanoda(tmp_path / "x.export", [], tmp_path / "n.json", driver.Budget(30))


def test_the_verify_step_ends_with_its_own_status_and_no_verdict_when_the_checker_is_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, "kill -KILL $$"))
    assert driver.verify(60, []) == driver.EXIT_CHECKER_KILLED
    assert verdict_of(driver) is None


def test_a_checker_that_crashes_of_another_signal_still_refuses_the_proof(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, "kill -SEGV $$"))
    assert driver.verify(60, []) == 0
    assert "kernel=rejected" in (verdict_of(driver) or "")


def test_the_checker_gets_the_same_stack_whatever_this_process_has(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hard = resource.getrlimit(resource.RLIMIT_STACK)[1]
    size = 32 * 1024 * 1024
    assert hard == resource.RLIM_INFINITY or hard >= size
    monkeypatch.setattr(driver, "CHECKER_STACK_BYTES", size)
    monkeypatch.setattr(
        driver, "CHECKER", checker(tmp_path, f'[ "$(ulimit -s)" = {size // 1024} ]')
    )
    assert driver._nanoda(tmp_path / "x.export", [], tmp_path / "n.json", driver.Budget(30))


@pytest.mark.parametrize("hard", [8 * 1024 * 1024, 16 * 1024 * 1024, 32 * 1024 * 1024])
def test_a_hard_stack_limit_below_the_wanted_size_is_not_raised(driver: Any, hard: int) -> None:
    pid = os.fork()
    if pid == 0:
        try:
            resource.setrlimit(resource.RLIMIT_STACK, (hard // 2, hard))
            driver._limit_stack()
            ok = resource.getrlimit(resource.RLIMIT_STACK) == (hard, hard)
        except BaseException:
            ok = False
        os._exit(0 if ok else 1)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0


def test_a_checker_that_runs_past_the_budget_is_killed_and_judges_nothing(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "survived"
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, f"sleep 60; touch {marker}"))
    started = time.monotonic()
    budget = driver.Budget(5)
    with pytest.raises(driver.BudgetSpentError):
        driver._nanoda(tmp_path / "x.export", [], tmp_path / "n.json", budget)
    assert time.monotonic() - started < 5
    time.sleep(0.5)
    assert not marker.exists()


def test_the_checker_is_given_the_allowed_axioms_and_the_canonical_file(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, "exit 0"))
    driver._nanoda(tmp_path / "x.export", ["propext"], tmp_path / "n.json", driver.Budget(30))
    config = json.loads((tmp_path / "n.json").read_text())
    assert config["export_file_path"] == str(tmp_path / "x.export")
    assert config["permitted_axioms"] == ["propext"]
    assert config["unpermitted_axiom_hard_error"] is True


def fake_trusted(driver: Any, monkeypatch: pytest.MonkeyPatch, names: list[Any]) -> None:
    """The trust step found `names`, and the trusted side exports the real `Nat.add_comm`
    closure."""
    give_targets(driver, names)

    def export(root: Path, module: str, wanted: Any, destination: Path, budget: Any = None) -> bool:
        shutil.copyfile(REAL, destination)
        return True

    monkeypatch.setattr(driver, "_export", export)


def verdict_of(driver: Any) -> str | None:
    path = driver.OUT / "verdict.txt"
    return path.read_text() if path.exists() else None


def test_a_reference_without_the_target_is_a_trusted_side_fault_not_a_malformed_export(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["No", "Such", "Theorem"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
    assert verdict_of(driver) is None


def test_a_reference_that_cannot_be_read_is_a_trusted_side_fault(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_targets(driver, [["Nat", "add_comm"]])

    def junk(root: Path, module: str, wanted: Any, destination: Path, budget: Any = None) -> bool:
        destination.write_text("not an export\n")
        return True

    monkeypatch.setattr(driver, "_export", junk)
    shutil.copyfile(REAL, driver.IN / "proof.export")
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE


def test_a_candidate_that_cannot_be_read_is_written_as_a_malformed_export(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    (driver.IN / "proof.export").write_text("not an export\n")
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == "export=malformed\n"


def test_a_candidate_that_is_too_large_is_written_as_too_large(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    original = driver.exportreader.read

    def read(path: str, interner: Any, max_bytes: int = 1 << 30, canonical: Any = None) -> Any:
        small = 1000 if path.endswith("proof.export") else max_bytes
        return original(path, interner, small, canonical)

    monkeypatch.setattr(driver.exportreader, "read", read)
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == "export=too_large\n"


@pytest.mark.parametrize(
    ("limit", "token"),
    [("MAX_RECORDS", "too_many_records"), ("MAX_CONSTANTS", "too_many_constants")],
)
def test_a_candidate_over_the_record_or_constant_limit_is_told_which_one(
    driver: Any, monkeypatch: pytest.MonkeyPatch, limit: str, token: str
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    original = driver.exportreader.read

    def read(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("proof.export"):
            monkeypatch.setattr(driver.exportreader, limit, 3)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(driver.exportreader, "read", read)
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == f"export={token}\n"


def test_a_candidate_with_a_line_over_the_line_limit_is_told_so(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    lines = REAL.read_bytes().splitlines(keepends=True)
    (driver.IN / "proof.export").write_bytes(lines[0] + b" " * (5 << 20) + b"\n")
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == "export=line_too_long\n"


def test_an_honest_candidate_is_judged_on_every_property_and_the_checker_reads_the_canonical_copy(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    seen: list[str] = []

    def accept(export: Path, allowed: list[str], config: Path, budget: Any) -> bool:
        seen.append(export.name)
        return True

    monkeypatch.setattr(driver, "_nanoda", accept)
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == (
        "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"
    )
    assert seen == ["canonical.export"]


def test_a_checker_cut_by_the_budget_leaves_no_verdict_and_ends_the_step_as_timed_out(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, "sleep 60"))
    started = time.monotonic()
    assert driver.verify(8, []) == driver.EXIT_BUDGET_SPENT
    assert time.monotonic() - started < 8
    assert verdict_of(driver) is None


@pytest.mark.parametrize(("body", "kernel"), [("exit 1", "rejected"), ("exit 0", "ok")])
def test_a_checker_that_finishes_is_still_believed_either_way(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, kernel: str
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "CHECKER", checker(tmp_path, body))
    assert driver.verify(60, []) == 0
    assert (verdict_of(driver) or "").endswith(f"kernel={kernel}\n")


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"), MemoryError()])
@pytest.mark.parametrize("where", ["canonical", "reference"])
def test_a_full_disk_or_memory_on_the_trusted_side_is_the_images_and_never_a_verdict(
    driver: Any, monkeypatch: pytest.MonkeyPatch, where: str, failure: BaseException
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "_nanoda", lambda *a, **k: True)
    if where == "canonical":
        original = driver.exportreader.read

        def read(path: str, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("canonical") is not None:
                raise failure
            return original(path, *args, **kwargs)

        monkeypatch.setattr(driver.exportreader, "read", read)
    else:
        first = driver._export

        def export(root: Path, module: str, wanted: Any, destination: Path, *a: Any) -> bool:
            if destination.name == "every.export":
                raise failure
            return first(root, module, wanted, destination, *a)  # type: ignore[no-any-return]

        monkeypatch.setattr(driver, "_export", export)
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
    assert verdict_of(driver) is None


def test_the_candidates_record_count_is_in_the_log_line_for_its_parse(
    driver: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_trusted(driver, monkeypatch, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    monkeypatch.setattr(driver, "_nanoda", lambda *a, **k: True)
    assert driver.verify(60, []) == 0
    found = re.search(r"relay-time parse-candidate .* records (\d+)", capsys.readouterr().err)
    assert found is not None
    assert int(found.group(1)) == len([x for x in REAL.read_bytes().splitlines() if x.strip()])


def test_a_trust_step_that_runs_past_its_budget_exits_with_the_budget_code(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(root: Path, budget: Any = None) -> list[Any]:
        time.sleep(30)
        return []

    monkeypatch.setattr(driver, "_trusted", slow)
    started = time.monotonic()
    assert driver.trust(6) == driver.EXIT_BUDGET_SPENT
    assert time.monotonic() - started < 6


def test_a_program_that_runs_past_the_budget_is_killed_with_its_children(
    driver: Any, tmp_path: Path
) -> None:
    marker = tmp_path / "survived"
    budget = driver.Budget(2)
    signal.setitimer(signal.ITIMER_REAL, 0)
    with pytest.raises(driver.BudgetSpentError):
        driver._run(["sh", "-c", f"(sleep 5; touch {marker}) & wait"], budget=budget)
    time.sleep(0.5)
    process = subprocess.run(["pgrep", "-f", f"touch {marker}"], capture_output=True, check=False)
    assert process.returncode != 0


@pytest.mark.parametrize(
    "parts",
    [["a.b"], ["«a»"], ["a»"], [""], [], "a", ["a", 1.5], ["a", None], ["a", True], ["a"] * 300],
)
def test_a_target_name_that_could_be_misread_is_refused(driver: Any, parts: Any) -> None:
    assert driver._plain(parts) is None


@pytest.mark.parametrize(
    "parts", [["Nat", "add_comm"], ["_private", "Init", 0, "x"], ["Ωmega", "name"]]
)
def test_an_ordinary_target_name_is_kept(driver: Any, parts: Any) -> None:
    assert driver._plain(parts) == parts


def test_a_trusted_file_whose_theorem_has_a_dotted_part_is_unusable(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def listed(argv: list[str], extra: str = "", budget: Any = None, **options: Any) -> Any:
        return subprocess.CompletedProcess(argv, 0, '["Foo","bar"]\n["a.b"]\n', "")

    monkeypatch.setattr(driver, "_run", listed)
    assert driver._targets(tmp_path) is None


def test_a_trusted_file_with_no_targets_or_too_many_is_unusable(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for lines in ("", "\n".join(f'["t{i}"]' for i in range(driver.MAX_TARGETS + 1))):

        def listed(
            argv: list[str], extra: str = "", budget: Any = None, _l: str = lines, **o: Any
        ) -> Any:
            return subprocess.CompletedProcess(argv, 0, _l, "")

        monkeypatch.setattr(driver, "_run", listed)
        assert driver._targets(tmp_path) is None


def test_the_build_step_reports_each_way_it_can_stop(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "_compile", lambda *a, **k: False)
    assert driver.build() == driver.EXIT_COMPILE_FAILED
    monkeypatch.setattr(driver, "_compile", lambda *a, **k: True)
    monkeypatch.setattr(
        driver, "_export", lambda *a, **k: (driver.OUT / "proof.export").touch() or False
    )
    assert driver.build() == driver.EXIT_EXPORT_FAILED
    monkeypatch.setattr(
        driver, "_export", lambda *a, **k: (driver.OUT / "proof.export").touch() or True
    )
    assert driver.build() == 0


def test_the_driver_refuses_arguments_it_does_not_know(driver: Any) -> None:
    assert driver.main([]) == 2
    assert driver.main(["verify"]) == 2
    assert driver.main(["verify", "soon"]) == 2
    assert driver.main(["build", "extra"]) == 2
    assert driver.main(["trust"]) == 2
    assert driver.main(["trust", "soon"]) == 2


def counter(tmp_path: Path, driver: Any, monkeypatch: pytest.MonkeyPatch) -> Path:
    events = tmp_path / "memory.events"
    events.write_text("low 0\nhigh 0\nmax 3\noom 1\noom_kill 1\n")
    monkeypatch.setattr(driver, "OOM_COUNTERS", (str(events),))
    return events


def raise_count(events: Path) -> str:
    return f"echo 'oom_kill 2' > {events}; kill -KILL $$"


def test_a_compiler_killed_while_the_oom_kill_count_rose_ends_the_build_with_its_own_status(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    events = counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, raise_count(events)))
    assert driver.build() == driver.EXIT_COMPILE_KILLED


def test_a_compiler_that_kills_itself_without_the_limit_is_a_failed_compile(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, "kill -KILL $$"))
    assert driver.build() == driver.EXIT_COMPILE_FAILED


def test_a_kill_with_no_readable_counter_is_a_failed_compile(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "OOM_COUNTERS", (str(tmp_path / "absent"),))
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, "kill -KILL $$"))
    assert driver.build() == driver.EXIT_COMPILE_FAILED


def test_a_trusted_compiler_killed_while_the_oom_kill_count_rose_ends_the_trust_step_as_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Trusted.lean").write_text("")
    events = counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, raise_count(events)))
    assert driver.trust(60) == driver.EXIT_COMPILE_KILLED
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, "kill -KILL $$"))
    assert driver.trust(60) == driver.EXIT_TRUSTED_UNUSABLE


def test_a_target_read_killed_while_the_oom_kill_count_rose_ends_the_trust_step_as_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Trusted.lean").write_text("")
    events = counter(tmp_path, driver, monkeypatch)
    read = f'[ "$1" = --run ] && {{ {raise_count(events)}; }}; exit 0'
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, read))
    assert driver.trust(60) == driver.EXIT_COMPILE_KILLED
    monkeypatch.setattr(
        driver, "LEAN", checker(tmp_path, '[ "$1" = --run ] && kill -KILL $$; exit 0')
    )
    assert driver.trust(60) == driver.EXIT_TRUSTED_UNUSABLE


def test_an_export_killed_while_the_oom_kill_count_rose_ends_the_build_as_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    events = counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, "exit 0"))
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, raise_count(events), "export.sh"))
    assert driver.build() == driver.EXIT_COMPILE_KILLED
    assert not (driver.OUT / driver.EXPORT_REPORT).exists()
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, "kill -KILL $$", "export.sh"))
    assert driver.build() == driver.EXIT_EXPORT_FAILED


def test_an_export_with_no_readable_counter_is_a_failed_export(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "OOM_COUNTERS", (str(tmp_path / "absent"),))
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, "exit 0"))
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, "kill -KILL $$", "export.sh"))
    assert driver.build() == driver.EXIT_EXPORT_FAILED


def test_a_trusted_export_killed_while_the_oom_kill_count_rose_ends_the_verify_step_as_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_targets(driver, [["Nat", "add_comm"]])
    events = counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, raise_count(events)))
    assert driver.verify(60, []) == driver.EXIT_COMPILE_KILLED
    assert verdict_of(driver) is None
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, "kill -KILL $$"))
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE


def test_a_closure_export_killed_while_the_oom_kill_count_rose_ends_the_verify_step_as_killed(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_targets(driver, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    events = counter(tmp_path, driver, monkeypatch)
    copy = f"if [ -e {tmp_path}/first ]; then {raise_count(events)}; fi; touch {tmp_path}/first; cat {REAL}"
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, copy))
    assert driver.verify(60, []) == driver.EXIT_COMPILE_KILLED
    assert verdict_of(driver) is None


@pytest.mark.parametrize("body", ["exit 1", "kill -SEGV $$"])
def test_a_compiler_that_fails_any_other_way_is_a_failed_compile(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, body))
    assert driver.build() == driver.EXIT_COMPILE_FAILED


def test_a_compiler_the_budget_kills_is_a_spent_budget_and_not_a_kill(
    driver: Any, tmp_path: Path
) -> None:
    script = checker(tmp_path, "sleep 30")
    try:
        with pytest.raises(driver.BudgetSpentError):
            driver._run([script], budget=driver.Budget(0.3))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def test_the_build_prints_its_marker_before_the_candidates_code(
    driver: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    seen: list[tuple[str, bool]] = []

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        seen.append((module, lean_steps.PHASE_LINE in capsys.readouterr().err))
        return False

    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "_compile", compile_)
    assert driver.build() == driver.EXIT_COMPILE_FAILED
    assert seen == [("Trusted.Target", True)]
    assert driver.PHASE_LINE == lean_steps.PHASE_LINE


def test_a_build_whose_output_directory_is_emptied_under_it_ends_as_a_failed_export(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "_compile", lambda *a, **k: True)

    def vanishing(*args: Any, **kwargs: Any) -> bool:
        (driver.OUT / "proof.export").unlink(missing_ok=True)
        return True

    monkeypatch.setattr(driver, "_export", vanishing)
    assert driver.build() == driver.EXIT_EXPORT_FAILED


def two_exports(driver: Any, monkeypatch: pytest.MonkeyPatch, second_works: bool) -> list[Any]:
    """The trusted side finds `Nat.add_comm`; its first export works, its second as told."""
    give_targets(driver, [["Nat", "add_comm"]])
    asked: list[Any] = []

    def export(root: Path, module: str, wanted: Any, destination: Path, budget: Any = None) -> bool:
        asked.append(wanted)
        if len(asked) == 2 and not second_works:
            return False
        shutil.copyfile(REAL, destination)
        return True

    monkeypatch.setattr(driver, "_export", export)
    shutil.copyfile(REAL, driver.IN / "proof.export")
    return asked


def test_a_second_trusted_export_that_fails_for_any_reason_but_size_is_the_images(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = two_exports(driver, monkeypatch, second_works=False)
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
    assert len(asked) == 2
    assert not (driver.OUT / "verdict.txt").exists()


def test_a_second_trusted_export_that_reached_the_size_limit_is_too_large(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_exports(driver, monkeypatch, second_works=False)
    monkeypatch.setattr(driver, "MAX_FILE_BYTES", 10)
    export = driver._export

    def fat(root: Path, module: str, wanted: Any, destination: Path, budget: Any = None) -> bool:
        done = export(root, module, wanted, destination, budget)
        if destination.name == "every.export":
            destination.write_bytes(b"x" * 10)
        return bool(done)

    monkeypatch.setattr(driver, "_export", fat)
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == "export=too_large\n"


def test_the_first_trusted_export_that_fails_before_any_candidate_byte_is_read_is_the_images(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_targets(driver, [["Nat", "add_comm"]])
    monkeypatch.setattr(driver, "_export", lambda *a, **k: False)
    read: list[str] = []
    original = driver.exportreader.read

    def watching(path: str, *args: Any, **kwargs: Any) -> Any:
        read.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(driver.exportreader, "read", watching)
    shutil.copyfile(REAL, driver.IN / "proof.export")
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
    assert read == []


@pytest.mark.parametrize("stage", ["compare", "canonical", "reference"])
def test_any_unexpected_failure_in_a_candidate_side_stage_is_a_malformed_export(
    driver: Any, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    two_exports(driver, monkeypatch, second_works=True)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("x")

    if stage == "compare":
        monkeypatch.setattr(driver.exportcompare, "compare", boom)
    elif stage == "canonical":
        monkeypatch.setattr(driver, "_candidate_names", boom)
    else:
        original = driver.exportreader.read

        def second(path: str, *args: Any, **kwargs: Any) -> Any:
            if path.endswith("every.export"):
                raise KeyError("x")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(driver.exportreader, "read", second)
    assert driver.verify(60, []) == 0
    assert verdict_of(driver) == "export=malformed\n"


def test_the_names_sent_to_the_trusted_side_keep_every_character_as_utf8(
    driver: Any, tmp_path: Path
) -> None:
    seen: list[str] = []

    def run(argv: list[str], extra: str = "", budget: Any = None, **options: Any) -> Any:
        seen.append(Path(argv[2]).read_bytes().decode("utf-8"))
        return subprocess.CompletedProcess(argv, 0, "", "")

    driver._run = run
    driver._export(tmp_path, "M", [["\U0001d538", "xé", 3]], tmp_path / "out.export")
    assert json.loads(seen[0]) == [["\U0001d538", "xé", 3]]
    assert "\\ud835" not in seen[0]
    assert "\U0001d538" in seen[0]


def test_a_step_out_of_time_while_the_oom_kill_count_rose_is_a_spent_budget_not_a_kill(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = counter(tmp_path, driver, monkeypatch)
    bump = f"echo 'oom_kill 2' > {events}; sleep 30"
    (driver.IN / "Trusted.lean").write_text("")
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, f'if [ "$1" = --run ]; then {bump}; fi'))
    assert driver.trust(6) == driver.EXIT_BUDGET_SPENT
    events.write_text("oom_kill 1\n")
    give_targets(driver, [["Nat", "add_comm"]])
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, bump, "export.sh"))
    assert driver.verify(6, []) == driver.EXIT_BUDGET_SPENT


def test_a_kill_is_judged_against_the_count_its_own_program_started_with(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (driver.IN / "Proof.lean").write_text("")
    give_targets(driver, [["t"]])
    events = counter(tmp_path, driver, monkeypatch)
    monkeypatch.setattr(driver, "LEAN", checker(tmp_path, f"echo 'oom_kill 2' > {events}; exit 0"))
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, "kill -KILL $$", "export.sh"))
    assert driver.build() == driver.EXIT_EXPORT_FAILED


def test_a_closure_export_that_kills_itself_after_an_earlier_count_rise_is_a_trusted_fault(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_targets(driver, [["Nat", "add_comm"]])
    shutil.copyfile(REAL, driver.IN / "proof.export")
    events = counter(tmp_path, driver, monkeypatch)
    body = (
        f"if [ -e {tmp_path}/first ]; then kill -KILL $$; fi; touch {tmp_path}/first; "
        f"echo 'oom_kill 2' > {events}; cat {REAL}"
    )
    monkeypatch.setattr(driver, "EXPORTER", checker(tmp_path, body, "export.sh"))
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
