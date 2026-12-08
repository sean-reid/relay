"""A run cut after a step is finished by the next, step by step, on the pinned OpenTofu."""

import pytest
from update_support import (
    ORDER,
    STALE_PAGE,
    Installed,
    index_page,
    lifecycle_topic,
    release_parameter,
    settings_file,
    settled,
    update,
)

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_a_run_cut_after_each_step_is_finished_by_the_next(installed: Installed) -> None:
    moto = installed.moto
    old = dict.fromkeys(ORDER, False)
    steps = ("infra", "broker", "worker", "api")
    for done_steps, step in enumerate(steps):
        cut = update(installed, stop=step)
        assert cut.code == 3, (step, cut.output[-3000:])
        moved = dict(zip(ORDER, [done_steps >= n for n in (1, 1, 1, 3)], strict=True))
        settled(installed, old | moved)
        assert (index_page(moto) != STALE_PAGE) is (done_steps >= 3), step
        assert (release_parameter(moto) == installed.head) is (done_steps >= 2), step
        assert (settings_file(moto)["worker_release"] == installed.head) is False, step
        assert lifecycle_topic(moto) != "arn:aws:sns:drifted", step
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
