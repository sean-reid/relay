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
    steps = {
        "infra": (False, False, False, False),
        "broker": (True, False, False, False),
        "worker": (True, True, True, False),
        "api": (True, True, True, True),
    }
    for index, (step, moved) in enumerate(steps.items()):
        cut = update(installed, stop=step)
        assert cut.code == 3, (step, cut.output[-3000:])
        settled(installed, dict(zip(ORDER, moved, strict=True)))
        assert (release_parameter(moto) == installed.head) is (index >= 2), step
        assert index_page(moto) == STALE_PAGE, step
        assert settings_file(moto)["worker_release"] == installed.base, step
        assert lifecycle_topic(moto) != "arn:aws:sns:drifted", step
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))
    assert index_page(moto) != STALE_PAGE
    assert settings_file(moto)["worker_release"] == installed.head
