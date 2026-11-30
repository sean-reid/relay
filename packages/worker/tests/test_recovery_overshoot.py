"""A request settled above its reservation through the real proxy, and a kill on either side of
its settled line: what recovery counts in each case."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from journal_support import KEY, MAX_TOKENS, MONTH, ask, journaling, leave_killed

from relay_gateway.admission import AttemptBinding
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Limits
from relay_store.scratch import Scratch
from relay_worker.recovery import recover_attempts
from relay_worker.request_journal import journal_beside
from relay_worker.run import _one_invocation

RUN = "run-0001"
# What the fake provider's answer costs, and a prompt count of 10 tokens that leaves the reservation
# (10 prompt tokens at 2.50 per million plus 1000 output tokens at 10.00 USD) below it.
ANSWERED = 11_722_000
RESERVED = 10_025_000


def test_a_kill_before_the_settled_line_counts_the_reservation_and_after_it_the_cost(
    tmp_path: Path, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    fake, api_base = upstream
    fake.requests.clear()
    fake.responder = None
    scratch = Scratch(tmp_path / "store")
    evidence = {n: leave_killed(scratch, RUN, n, journal=False) for n in (1, 2)}
    limits = Limits(attempt=10**9, task=10**9, run=10**9, month=10**9)
    with journaling(scratch, fake, api_base, counted=10) as stack:
        for n in (1, 2):
            stack.journals.open(RUN, "api", f"api-{n}", 10**9)
            binding = AttemptBinding(
                run_id=RUN,
                task_id="api",
                attempt_id=f"api-{n}",
                month=MONTH,
                model="claude-sonnet-5-5",
                max_output_tokens=MAX_TOKENS,
            )
            token = stack.handle.issue(binding, limits, timedelta(minutes=5))
            assert ask(stack.handle.base_url, token).status_code == 200
            assert stack.handle.drain(binding)
            assert stack.handle.spent(binding).nanos == ANSWERED

    journals = {n: journal_beside(evidence[n].with_suffix("")) for n in (1, 2)}
    lines = journals[2].read_bytes().splitlines(keepends=True)
    assert [json.loads(line)["event"] for line in lines] == ["open", "sent", "settled"]
    assert json.loads(lines[1])["reserved"] == RESERVED
    assert json.loads(lines[2])["nanos"] == ANSWERED
    journals[2].write_bytes(b"".join(lines[:2]))

    with _one_invocation(scratch) as held:
        recover_attempts(scratch, lambda message: None, held)
    after = json.loads(evidence[1].read_text())
    before = json.loads(evidence[2].read_text())
    assert (after["ledger_nanos"], after["held_nanos"]) == (ANSWERED, 0)
    assert (before["ledger_nanos"], before["held_nanos"]) == (0, RESERVED)
    assert ANSWERED - RESERVED == 1_697_000
