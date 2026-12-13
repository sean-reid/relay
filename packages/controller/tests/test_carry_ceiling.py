"""The ceiling a handoff that carries asks its owner to approve counts the tasks that run only."""

from carry_support import WITHOUT_GUIDE, Clock, first
from carry_support import backend as backend
from slice_support import prepare_slice

from relay_cli.carry import CarryFrom
from relay_cli.review import build
from relay_store.backend import Backend
from repo_fixture import Repo


def test_the_ceiling_leaves_out_the_budgets_of_the_tasks_carried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    directory, prepared = prepare_slice(repo, carry_from=CarryFrom(earlier, backend))

    data = build(directory, repo.root)

    assert prepared.carried == ("api", "cli")
    assert data["money"]["gross_ceiling_usd"] == "4.00"
    assert data["agreeing"]["gross_ceiling_usd"] == "4.00"


def test_the_ceiling_of_a_handoff_that_carries_nothing_is_the_whole_one(
    backend: Backend, repo: Repo
) -> None:
    directory, _ = prepare_slice(repo)
    assert build(directory, repo.root)["money"]["gross_ceiling_usd"] == "6.00"
