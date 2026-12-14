"""`relay-controller vet --try-proofs` end to end: the real agent in the real Lean image behind
the real gateway, a scripted provider, and the real Lean checks on what the agent writes."""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from lean_image import lean_sandboxes as lean_sandboxes
from sandbox_fixtures import net_mode as net_mode
from slice_support import init_repo
from typer.testing import CliRunner
from vet_attack_support import NEGATED_OFF_BY_ONE, build

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_controller import vet_main
from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.main import main as controller
from relay_domain.catalog import load_catalog
from relay_domain.cost import settled_nanos
from relay_domain.money import format_usd, from_nanos
from relay_domain.routes import DEFAULT_ROUTES, SMALL_CODE
from relay_domain.usage import normalize
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.serve import run_app

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

SECRET = "sk-ant-provider-secret-for-tests"
SMALL = DEFAULT_ROUTES[SMALL_CODE]
EACH = settled_nanos(normalize(USAGE), load_catalog().price(SMALL.model))
PROOFS = {
    "odd_sum_late": None,
    "odd_sum_late_negation": NEGATED_OFF_BY_ONE,
    "never": "theorem never (n : Nat) (h : n < 0) : n = 5 := by\n  omega\n",
    "never_negation": None,
}
REPORT = {
    "status": "candidate",
    "summary": "Wrote a proof.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
GAVE_UP = REPORT | {"status": "failed", "summary": "Found no proof."}


def model(files: dict[str, str | None]) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """A provider script: write the proof file the goal names, or give up, then report."""

    def answer(body: dict[str, Any]) -> list[dict[str, Any]]:
        first = json.dumps(body["messages"][0])
        name = next(n for n in files if f"Prove `{n}` in" in first)
        text = files[name]
        turns = sum(message["role"] == "assistant" for message in body["messages"])
        (report,) = [t["name"] for t in body["tools"] if "StructuredOutput" in t["name"]]
        path = first.split(f"Prove `{name}` in ")[1].split(".lean")[0] + ".lean"
        if text is not None and turns == 0:
            command = f"cat > {path} <<'RELAY_EOF'\n{text}RELAY_EOF"
            return [
                {
                    "type": "tool_use",
                    "id": "toolu_fake01",
                    "name": "Bash",
                    "input": {"command": command},
                }
            ]
        if turns == (1 if text is not None else 0):
            done = {"type": "tool_use", "id": "toolu_fake02", "name": report}
            return [done | {"input": REPORT if text is not None else GAVE_UP}]
        return [{"type": "text", "text": "Done."}]

    return answer


@pytest.fixture
def provider(net_mode: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    fake = FakeUpstream()
    fake.responder = model(PROOFS)
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"


def test_the_attempts_run_as_agent_sessions_and_their_proofs_are_checked(
    provider: tuple[FakeUpstream, str],
    lean_sandboxes: Sandboxes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake, api_base = provider
    lean_sandboxes.ready(["lean@4.36.0"])
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: lean_sandboxes)
    assignments: list[dict[str, Any]] = []
    agent = DockerSandbox.run

    def recording(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        assignments.append(json.loads(kwargs["files"]["assignment.json"].read_text()))
        return agent(self, *args, **kwargs)

    monkeypatch.setattr(DockerSandbox, "run", recording)
    out = build(init_repo(tmp_path / "project"), tmp_path, only=("off-by-one", "vacuous"))

    argv = ["vet", str(out), "--try-proofs", "--provider-base", api_base, "--try-turns", "7"]
    assert controller(argv) == 0
    said = capsys.readouterr().out
    assert "task off-by-one: negation proved, the statement is false as written" in said
    assert "task vacuous: proved in " in said
    sent = fake.sent()
    assert {request["body"]["model"] for request in sent} == {SMALL.model}
    assert {request["headers"]["x-api-key"] for request in sent} == {SECRET}
    assert len(sent) == 6
    total = format_usd(from_nanos(len(sent) * EACH))
    assert f"spent ${total} on the proof attempts" in said

    assert len(assignments) == 4
    assert {item["max_turns"] for item in assignments} == {7}
    assert {item["model"] for item in assignments} == {SMALL.model}
    assert {item["kind"] for item in assignments} == {"lean_proof"}

    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    by_task = {item.task: item.attack for item in record.statements}
    off, vacuous = by_task["off-by-one"], by_task["vacuous"]
    assert off is not None
    assert vacuous is not None
    assert (off.reading, off.negation.proof_lines) == ("negation_proved", 3)
    assert off.proof.outcome == "not_proved"
    assert vacuous.reading == "proved"
    assert vacuous.proof.proof_lines == 1
    assert off.spent_usd + vacuous.spent_usd == Decimal(total)

    assert prepare(out, tmp_path / "project").ready
    screen = CliRunner().invoke(app, ["review", str(out), "--repo", str(tmp_path / "project")])
    assert "NEGATION PROVED" in screen.output
    assert "likely trivial or vacuous" in screen.output
