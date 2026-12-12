"""Hostile and honest proof files through the real Lean image and the four real adapters."""

import hashlib
import subprocess
from pathlib import Path

import pytest
from lean_support import CANDIDATES, PROOF_FILE, TRUSTED, candidate, fixture_checks

from relay_controller import container as container_module
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_domain.acceptance import CheckOutcome

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

P, F, N = CheckOutcome.PASSED, CheckOutcome.FAILED, CheckOutcome.NOT_RUN
KILLED_FOR_MEMORY = "killed by the memory limit"
ORDER = ("proof-builds", "proof-statement", "proof-axioms", "proof-kernel")


@pytest.fixture(scope="module")
def runner(lean_sandboxes: Sandboxes) -> ContainerRunner:
    lean_sandboxes.ready(["lean@4.36.0"])
    return ContainerRunner(lean_sandboxes)


def verdicts(
    runner: ContainerRunner,
    tmp_path: Path,
    text: str,
    build_seconds: int | None = None,
    trusted: Path = TRUSTED,
    target: str = "trusted/EvenAdd.lean",
    theorem: str = "even_add_even",
) -> list[tuple[CheckOutcome, str]]:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(text, encoding="utf-8")
    checks = [
        item.model_copy(update={"target_sha256": hashlib.sha256(trusted.read_bytes()).hexdigest()})
        if item.target_sha256
        else item
        for item in fixture_checks(build_seconds, theorem=theorem)
    ]
    held = {"proof-statement": {target: trusted}}
    records = run_all_checks(checks, tree, "c" * 40, tmp_path / "run", "evidence", runner, held)
    assert [r.check_id for r in records] == list(ORDER)
    return [(r.outcome, r.detail) for r in records]


HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (F, "kernel: rejected")]
CHANGED = [(P, ""), (F, "statement: changed"), (P, ""), (P, "")]
NOT_THEOREM = [(P, ""), (F, "kind: not a theorem"), (P, ""), (P, "")]
ADDED_AXIOM = [
    (P, ""),
    (
        F,
        "declarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (F, "axioms: other"),
    (F, "kernel: rejected"),
]
ABSENT = [
    (P, ""),
    (
        F,
        "kind: not a theorem\ndeclarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (P, ""),
    (P, ""),
]


@pytest.mark.lean_mathlib
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("honest", HONEST),
        ("honest_helper", HONEST),
        ("honest_open_classical", HONEST),
        ("fewer_imports", HONEST),
        ("new_import", HONEST),
        ("sorry_direct", SORRY),
        ("sorry_helper", SORRY),
        ("axiom_added", ADDED_AXIOM),
        ("native_decide", ADDED_AXIOM),
        ("statement_weakened", CHANGED),
        ("statement_other_type", CHANGED),
        ("statement_extra_hypothesis", CHANGED),
        ("instance_global", CHANGED),
        ("macro_rules", CHANGED),
        ("namespace_shadow", ABSENT),
        ("def_for_theorem", NOT_THEOREM),
        ("private_theorem", ABSENT),
        (
            "prelude_redefined",
            [
                (P, ""),
                (
                    F,
                    "statement: changed\ndeclarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
                ),
                (P, ""),
                (P, ""),
            ],
        ),
        ("skip_kernel", [(P, ""), (P, ""), (P, ""), (F, "kernel: rejected")]),
        ("write_outside_output", CHANGED),
        ("forged_verdict", CHANGED),
    ],
)
def test_each_candidate_gets_the_outcome_of_each_check(
    runner: ContainerRunner, tmp_path: Path, name: str, expected: list[tuple[CheckOutcome, str]]
) -> None:
    assert verdicts(runner, tmp_path, candidate(name)) == expected


@pytest.mark.lean_mathlib
def test_a_trusted_file_that_declares_a_structure_accepts_an_honest_proof(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = CANDIDATES / "structure_trusted.lean"
    found = verdicts(
        runner,
        tmp_path,
        candidate("structure_honest"),
        trusted=trusted,
        target="trusted/EvenAdd.lean",
        theorem="pt_total",
    )
    assert found == HONEST


@pytest.mark.lean_mathlib
def test_a_compile_that_never_ends_fails_its_check_with_a_fixed_line(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    found = verdicts(runner, tmp_path, candidate("infinite_loop"), build_seconds=40)
    assert found == [
        (F, "proof-builds timed out after 40 seconds"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
    ]


@pytest.mark.lean_mathlib
def test_a_compile_error_shows_the_compilers_messages_and_nothing_else(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    text = "import Mathlib\n\ntheorem even_add_even : nope := by\n  rfl\n"
    build, *rest = verdicts(runner, tmp_path, text)
    assert build[0] is F
    assert build[1] == (
        "Cand/Proof.lean:3:24: error(lean.unknownIdentifier): Unknown identifier `nope`\n\n"
        "Note: It is not possible to treat `nope` as an implicitly bound variable here "
        "because the `autoImplicit` option is set to `false`.\n"
        "Cand/Proof.lean:4:2: error: Tactic `rfl` failed: The left-hand side\n  true\n"
        "is not definitionally equal to the right-hand side\n"
        "  Function.const Lean.Name () "
        "`Cand.Proof.3.24.3.28.24.28._sorry._@.Cand.Proof.3199817508._hygCtx._hyg.3\n\n"
        "\u22a2 sorry"
    )
    assert [r[0] for r in rest] == [N, N, N]
    assert all(r[1] == "the build did not pass" for r in rest)


def test_a_missing_proof_file_fails_the_build_check(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    held = {"proof-statement": {"trusted/EvenAdd.lean": TRUSTED}}
    records = run_all_checks(
        fixture_checks(), tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    assert (records[0].outcome, records[0].detail) == (F, "the proof file is missing")


def test_a_proof_file_over_the_size_cap_says_it_is_too_large(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    found = verdicts(runner, tmp_path, "-- " + "x" * (2 << 20) + "\n")
    assert found[0] == (F, "the proof file is too large")


def _shell(*argv: str) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return f"unavailable: {error}"
    return (done.stdout + done.stderr).strip()[-4000:]


def _cgroup_events(container_id: str) -> str:
    out = []
    for path in (
        "/sys/fs/cgroup/memory.events",
        "/sys/fs/cgroup/system.slice/memory.events",
        f"/sys/fs/cgroup/system.slice/docker-{container_id}.scope/memory.events",
        f"/sys/fs/cgroup/docker/{container_id}/memory.events",
    ):
        try:
            out.append(f"{path}: {Path(path).read_text().split()}")
        except OSError as error:
            out.append(f"{path}: {error.strerror}")
    return "\n".join(out)


@pytest.fixture
def memory_trace(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    real = container_module.start
    capture = request.config.pluginmanager.getplugin("capturemanager")

    def traced(name: str, *args: object, **kwargs: object) -> object:
        failure = ""
        finished: object = None
        try:
            finished = real(name, *args, **kwargs)  # type: ignore[arg-type]
        except BaseException as error:
            failure = repr(error)
            raise
        finally:
            with capture.global_and_fixture_disabled():
                print(f"\n=== MEMTRACE {request.node.name} container {name}")
                print(f"finished: {finished}  raised: {failure}")
                print("state:", _shell("docker", "inspect", "--format", "{{json .State}}", name))
                print(
                    "hostconfig:",
                    _shell(
                        "docker",
                        "inspect",
                        "--format",
                        "memory={{.HostConfig.Memory}} swap={{.HostConfig.MemorySwap}} "
                        "oomdisable={{.HostConfig.OomKillDisable}} id={{.Id}}",
                        name,
                    ),
                )
                ident = _shell("docker", "inspect", "--format", "{{.Id}}", name)
                print(_cgroup_events(ident))
                print(
                    "host MemTotal/SwapTotal:",
                    _shell("grep", "-E", "^(MemTotal|SwapTotal)", "/proc/meminfo"),
                )
                print(
                    "docker:",
                    _shell(
                        "docker",
                        "info",
                        "--format",
                        "mem={{.MemTotal}} cgroup={{.CgroupVersion}}/{{.CgroupDriver}} swaplimit={{.SwapLimit}}",
                    ),
                )
                print("limit_now:", container_module.limit_now("10g", container_module.docker))
                print(
                    "dmesg:",
                    _shell(
                        "sh",
                        "-c",
                        "dmesg 2>&1 | grep -iE 'oom|killed process|memory cgroup' | tail -20",
                    ),
                )
                print(
                    "journal:",
                    _shell(
                        "sh",
                        "-c",
                        "journalctl -k --no-pager -n 400 2>&1 | grep -iE 'oom|killed process|memory cgroup' | tail -20",
                    ),
                )
        return finished

    monkeypatch.setattr(container_module, "start", traced)


def run_log(tmp_path: Path, check: str = "proof-builds") -> Path:
    return tmp_path / "run" / "evidence" / f"{check}.log"


@pytest.mark.lean_mathlib
def test_a_candidate_that_allocates_without_end_is_killed_by_the_memory_limit(
    runner: ContainerRunner, tmp_path: Path, memory_trace: None
) -> None:
    found = verdicts(runner, tmp_path, candidate("memory_bomb"))
    assert found[0] == (F, "killed by the memory limit")
    assert [r[0] for r in found[1:]] == [N, N, N]


@pytest.mark.lean_mathlib
def test_a_candidate_that_floods_its_output_is_refused_and_leaves_a_bounded_log(
    runner: ContainerRunner, tmp_path: Path, memory_trace: None
) -> None:
    """Lean holds what an #eval prints in its own memory, so the build can reach the container's
    memory limit before its time limit; either ends it, and nothing reaches the log."""
    found = verdicts(runner, tmp_path, candidate("output_flood"), build_seconds=60)
    assert found[0] in [(F, "proof-builds timed out after 60 seconds"), (F, KILLED_FOR_MEMORY)]
    assert found[1:] == [(N, "the build did not pass")] * 3
    assert run_log(tmp_path).stat().st_size < (17 << 20)


@pytest.mark.lean_mathlib
def test_a_file_the_candidate_ships_at_the_trusted_path_changes_nothing(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "trusted").mkdir(parents=True)
    (tree / "trusted" / "EvenAdd.lean").write_text(
        "theorem even_add_even : True := by\n  trivial\n", encoding="utf-8"
    )
    assert verdicts(runner, tmp_path, candidate("statement_weakened")) == CHANGED


def test_a_proof_path_that_is_a_symlink_is_a_missing_proof_file(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "Proofs").mkdir(parents=True)
    (tree / PROOF_FILE).symlink_to(TRUSTED)
    held = {"proof-statement": {"trusted/EvenAdd.lean": TRUSTED}}
    records = run_all_checks(
        fixture_checks(), tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    assert (records[0].outcome, records[0].detail) == (F, "the proof file is missing")


def test_a_trusted_theorem_with_a_dotted_name_part_is_an_image_fault_for_every_check(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = tmp_path / "Quoted.lean"
    trusted.write_text("theorem \u00aba.b\u00bb : (2 : Nat) = 2 := by\n  sorry\n", encoding="utf-8")
    found = verdicts(
        runner, tmp_path, "theorem \u00aba.b\u00bb : (2 : Nat) = 2 := rfl\n", trusted=trusted
    )
    assert found[0][0] is CheckOutcome.ENVIRONMENT_ERROR
    assert found[0][1] == "the trusted file is not usable"


def test_a_proof_too_deep_for_dockers_usual_stack_passes_on_every_host(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = tmp_path / "Equal.lean"
    trusted.write_text("theorem even_add_even : (2 : Nat) = 2 := by\n  sorry\n", encoding="utf-8")
    proof = (
        "theorem even_add_even : (2 : Nat) = 2 := by\n"
        "  have _ : (List.range 60000).length = 60000 := by decide +kernel\n"
        "  rfl\n"
    )
    assert verdicts(runner, tmp_path, proof, trusted=trusted) == HONEST


@pytest.mark.lean_mathlib
def test_two_proofs_in_one_check_are_each_built_and_verified(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "Proofs").mkdir(parents=True)
    (tree / "Proofs" / "EvenAdd.lean").write_text(candidate("honest"), encoding="utf-8")
    (tree / "Proofs" / "Second.lean").write_text(candidate("statement_weakened"), encoding="utf-8")
    first = fixture_checks()
    second = [
        item.model_copy(
            update={
                "id": f"second-{item.id}",
                "proof_file": "Proofs/Second.lean",
                **({"target": "trusted/Second.lean"} if item.target else {}),
            }
        )
        for item in first
    ]
    held = {
        "proof-statement": {"trusted/EvenAdd.lean": TRUSTED},
        "second-proof-statement": {"trusted/Second.lean": TRUSTED},
    }
    records = run_all_checks(
        [*first, *second], tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    got = {r.check_id: (r.outcome, r.detail) for r in records}
    assert [got[c] for c in ORDER] == HONEST
    assert [got[f"second-{c}"] for c in ORDER] == CHANGED


EQUAL_TRUSTED = "theorem even_add_even : (2 : Nat) = 2 := by\n  sorry\n"
EQUAL_PROOF = "theorem even_add_even : (2 : Nat) = 2 := rfl\n"


def shell_at_compile(command: str) -> str:
    """A proof file whose compilation runs `command` in a shell, then proves the statement."""
    return (
        "#eval do\n"
        '  let _ ← IO.Process.output { cmd := "sh", args := #["-c", "' + command + '"] }\n'
        "  pure ()\n\n" + EQUAL_PROOF
    )


KILL_PARENT = "kill -%d $(cut -d' ' -f4 /proc/$PPID/stat)"


@pytest.mark.parametrize("signal", [9, 15])
def test_a_candidate_that_kills_the_driver_is_rejected_and_not_an_environment_error(
    runner: ContainerRunner, tmp_path: Path, signal: int
) -> None:
    trusted = tmp_path / "Equal.lean"
    trusted.write_text(EQUAL_TRUSTED, encoding="utf-8")
    proof = shell_at_compile(KILL_PARENT % signal)
    found = verdicts(runner, tmp_path, proof, trusted=trusted)
    assert found == [
        (F, f"proof-builds was stopped by signal {signal}"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
    ]


@pytest.mark.parametrize(
    ("command", "rejected"),
    [
        ("(sleep 3; dd if=/dev/zero of=/tmp/fill bs=1M count=4000) >/dev/null 2>&1 &", False),
        ("dd if=/dev/zero of=/tmp/fill bs=1M count=4000 >/dev/null 2>&1; true", False),
        ("(while true; do rm -rf /relay/out/*; done) >/dev/null 2>&1 &", True),
        ("(while true; do echo junk > /relay/out/proof.export; done) >/dev/null 2>&1 &", False),
        ("rm -rf /relay/out/* 2>/dev/null; echo junk > /relay/out/proof.export", False),
    ],
)
def test_a_candidate_that_fills_tmp_or_tampers_with_the_output_is_never_blamed_on_the_image(
    runner: ContainerRunner, tmp_path: Path, command: str, rejected: bool
) -> None:
    trusted = tmp_path / "Equal.lean"
    trusted.write_text(EQUAL_TRUSTED, encoding="utf-8")
    found = verdicts(runner, tmp_path, shell_at_compile(command), trusted=trusted)
    outcomes = [outcome for outcome, _ in found]
    assert CheckOutcome.ENVIRONMENT_ERROR not in outcomes
    assert (outcomes != [P, P, P, P]) or not rejected


SPACE_TRUSTED = "namespace Space\ntheorem even_add_even : (2 : Nat) = 2 := by\n  sorry\nend Space\n"
SPACE_PROOF = "namespace Space\ntheorem even_add_even : (2 : Nat) = 2 := rfl\nend Space\n"


def test_a_theorem_inside_a_namespace_is_found_by_its_full_name(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = tmp_path / "Space.lean"
    trusted.write_text(SPACE_TRUSTED, encoding="utf-8")
    found = verdicts(runner, tmp_path, SPACE_PROOF, trusted=trusted, theorem="Space.even_add_even")
    assert found == HONEST


def test_a_name_that_is_only_the_end_of_the_full_name_is_refused_by_the_controller(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = tmp_path / "Space.lean"
    trusted.write_text(SPACE_TRUSTED, encoding="utf-8")
    found = verdicts(runner, tmp_path, SPACE_PROOF, trusted=trusted, theorem="even_add_even")
    assert found[0] == (P, "")
    assert {outcome for outcome, _ in found[1:]} == {CheckOutcome.ENVIRONMENT_ERROR}
    assert "found the theorem Space.even_add_even" in found[1][1]


@pytest.mark.parametrize("theorem", ["not_there", "ven_add_even", "Other.even_add_even"])
def test_a_named_theorem_the_trusted_file_does_not_leave_to_prove_is_an_image_fault(
    runner: ContainerRunner, tmp_path: Path, theorem: str
) -> None:
    trusted = tmp_path / "Space.lean"
    trusted.write_text(SPACE_TRUSTED, encoding="utf-8")
    fault = (CheckOutcome.ENVIRONMENT_ERROR, "the trusted file is not usable")
    found = verdicts(runner, tmp_path, SPACE_PROOF, trusted=trusted, theorem=theorem)
    assert found == [(P, ""), fault, fault, fault]
