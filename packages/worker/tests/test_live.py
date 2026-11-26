"""One tiny real task on the small model. It spends real money, a cent or two.

Run with RELAY_LIVE=1 and RELAY_PROVIDER_API_KEY set, with the agent group installed:
    uv run --group agent pytest packages/worker/tests/test_live.py -s
"""

import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from local_sandbox import LocalSandbox

from relay_controller.worker import Assignment
from relay_domain.manifest import RunManifest
from relay_domain.results import ResultStatus
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_gateway.serve import Serving, serving
from relay_worker import DEFAULT_ROUTES, SdkWorker

pytestmark = pytest.mark.skipif(
    not (os.environ.get("RELAY_LIVE") and os.environ.get(PROVIDER_KEY_ENV)),
    reason="live provider checks are opt-in",
)
pytest.importorskip("claude_agent_sdk")


@pytest.fixture
def live_gateway() -> Iterator[Serving]:
    with serving() as handle:
        yield handle


def test_a_tiny_real_task_is_done_committed_and_metered(
    live_gateway: Serving,
    assignment: Assignment,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    tmp_path: Path,
) -> None:
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(
        update={"model": "claude-haiku-5-5", "effort": "low", "max_turns": 12}
    )
    worker = SdkWorker(
        LocalSandbox(),
        live_gateway,
        commit,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("50.00"),
        evidence_dir=tmp_path / "evidence",
        routes={assignment.task.route_policy: route},
    )
    brief = "Create src/reach.txt containing the single line: reach."
    assignment = replace(assignment, brief=brief, feedback=())
    result = worker.work(assignment)
    assert result.status is ResultStatus.CANDIDATE
    assert (assignment.tree / "src/reach.txt").read_text().strip() == "reach"
    evidence = json.loads(next((tmp_path / "evidence").rglob("*.json")).read_text())
    assert evidence["ledger_nanos"] > 0
    assert evidence["unresolved"] == 0
    subprocess.run(["git", "-C", str(assignment.tree), "cat-file", "-e", "HEAD"], check=True)
    print(f"\nlive: {json.dumps(evidence, indent=2)}")
