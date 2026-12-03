"""One worker attempt in a process of its own, for a test to kill with SIGKILL.

    killable_attempt.py ROOT API_BASE RUN_ID NUMBER SCENARIO

The attempt runs through the real gateway, with journals, against the provider at API_BASE. The
sandbox posts one request for `first` and two for `second`, and a request the provider holds stays
in flight until the process is killed. For `settled` it posts two, prints `settled`, and sleeps as
a tool command would. Each request waits for its settled line before the next, so a kill never
falls in the gap between a response and its line.
"""

import sys
import time
from decimal import Decimal
from pathlib import Path

import httpx
from scripted import ScriptedSandbox

from relay_controller.worker import Assignment
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_gateway.serve import serving
from relay_store.scratch import Scratch
from relay_worker import SdkWorker
from relay_worker.request_journal import AttemptJournals

MANIFEST = Path(__file__).parents[4] / "fixtures/handoffs/local-slice/run.yaml"
MAX_TOKENS = 1000


def post(base_url: str, token: str) -> None:
    httpx.post(
        f"{base_url}/v1/messages",
        json={
            "model": "claude-sonnet-5-5",
            "max_tokens": MAX_TOKENS,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
        timeout=600,
    ).raise_for_status()


def refuse(tree: Path, message: str) -> str:
    raise RuntimeError("a killed attempt commits nothing")


def main(root: str, api_base: str, run_id: str, number: str, scenario: str) -> None:
    scratch = Scratch(Path(root))
    directory = scratch.run_directory(run_id) / "evidence"
    manifest = RunManifest.model_validate(load_yaml(MANIFEST.read_text(encoding="utf-8")))
    task = manifest.tasks[0]
    tree = Path(root) / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    assignment = Assignment(
        run_id=run_id,
        task=task,
        route_policy=task.route_policy,
        rung=0,
        attempt_id=f"{task.id}-{number}",
        number=int(number),
        base_commit="b" * 40,
        tree=tree,
        brief="Add the reach function notes.",
        feedback=(),
    )

    def behave(tree: Path, out: Path) -> int | None:
        token = sandbox.calls[-1]["env"]["RELAY_ATTEMPT_TOKEN"]
        journal = journals.path(run_id, task.id, assignment.attempt_id)
        for done in range({"first": 1, "second": 2, "settled": 2}[scenario]):
            post(handle.base_url, token)
            while scenario != "first" and journal.read_bytes().count(b'"event":"settled"') <= done:
                time.sleep(0.02)
        if scenario == "settled":
            print("settled", flush=True)
            time.sleep(3600)
        return 0

    sandbox = ScriptedSandbox(behave)
    journals = AttemptJournals(directory)
    with serving(api_base=api_base, journal=journals) as handle:
        SdkWorker(
            sandbox,
            handle,
            refuse,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=Decimal("50.00"),
            evidence_dir=directory,
            month="2026-11",
        ).work(assignment)


if __name__ == "__main__":
    main(*sys.argv[1:])
