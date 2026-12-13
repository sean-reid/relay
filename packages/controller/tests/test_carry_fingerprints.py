"""What a check holds out, and the statement a Lean task proves, decide whether it carries."""

import json
from pathlib import Path

from held_out_support import HIDDEN, SCRIPT, prepare_held_out, submit_held_out
from lean_reuse_support import (
    CODE_TASK,
    FILES,
    LEAN_TASKS,
    NOTES_CHECK,
    ONE,
    Lean,
    carried,
    spec_of,
    submitted,
)
from question_support import Ticking
from slice_support import OWNER, T0

from bundle_fixture import seam
from relay_cli.carry import CarryFrom
from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_cli.review import build
from relay_cli.review_text import render
from relay_cli.submit import submit
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_domain.carry import CARRY_FILE, CarryRecord
from relay_domain.loading import load_json
from relay_domain.states import RunState
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo


def read(store: LocalStore, run_id: str) -> CarryRecord:
    path = store.input_file(store.run(run_id).input_revision, CARRY_FILE)
    return CarryRecord.model_validate(load_json(path.read_text("utf-8")))


def edit_hidden(directory: Path) -> None:
    hidden = directory / HIDDEN
    hidden.write_text(hidden.read_text() + "# one more case\n")


def test_a_task_carries_while_its_held_out_files_are_the_same_and_reopens_when_they_change(
    store: LocalStore, repo: Repo
) -> None:
    earlier = submit_held_out(repo, store)
    done = carry(
        *seam(store),
        earlier,
        lambda workspace: ScriptedWorker(SCRIPT, workspace.commit_all),
        Ticking(),
        scripted=True,
    )
    assert done.state is RunState.PUBLISHING
    source = CarryFrom(earlier, file_backend(store.root))

    same = read(store, submit_held_out(repo, store, carry_from=source))
    assert [item.id for item in same.carried] == ["api"]

    changed = read(store, submit_held_out(repo, store, carry_from=source, held=edit_hidden))
    assert changed.carried == ()
    (api,) = changed.open
    assert (api.id, api.reason, api.changed) == ("api", "check api-held-out changed", True)


def test_a_proof_task_reopens_when_the_statement_it_proves_changes_and_the_others_carry(
    store: LocalStore, repo: Repo, tmp_path: Path
) -> None:
    earlier = submitted(tmp_path, repo, store)
    assert carried(store, earlier, Ticking(), Lean()).state is RunState.PUBLISHING
    assert FILES["Lib/One.lean"] == ONE
    repo.write("Lib/One.lean", ONE.replace("n + n", "2 * n"))
    repo.commit("state it another way")

    (tmp_path / "again").mkdir()
    out = tmp_path / "second"
    done = initialize(
        spec_of(tmp_path / "again", [*LEAN_TASKS, CODE_TASK], [NOTES_CHECK]), out, repo.root
    )
    assert done.problems == []
    source = CarryFrom(earlier, file_backend(store.root))
    prepared = prepare(out, repo.root, carry_from=source)
    assert prepared.ready, prepared.problems
    assert prepared.manifest is not None
    run_id = submit(out, store, store, OWNER, T0).run.run_id

    found = read(store, run_id)
    reasons = {item.id: (item.reason, item.changed) for item in found.open}
    assert [item.id for item in found.carried] == ["solo"]
    assert reasons["one"][1] is True
    assert reasons["one"][0] == "check one-statement changed"
    assert reasons["two"][1] is True
    assert reasons["docs"] == (f"run {earlier} has no task docs", False)


MARK = "the new hidden case names the sink twice"


def test_a_held_out_file_that_changed_is_named_in_review_and_its_content_is_not(
    store: LocalStore, repo: Repo
) -> None:
    earlier = submit_held_out(repo, store)
    carry(
        *seam(store),
        earlier,
        lambda workspace: ScriptedWorker(SCRIPT, workspace.commit_all),
        Ticking(),
        scripted=True,
    )

    def edit(directory: Path) -> None:
        hidden = directory / HIDDEN
        hidden.write_text(hidden.read_text() + f"# {MARK}\n")

    directory = prepare_held_out(
        repo, carry_from=CarryFrom(earlier, file_backend(store.root)), held=edit
    )
    data = build(directory, repo.root)

    assert data["carry"]["changed"] == [{"id": "api", "reason": "check api-held-out changed"}]
    assert MARK not in render(data)
    assert MARK not in json.dumps(data)
