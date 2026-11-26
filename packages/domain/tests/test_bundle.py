import json

from relay_domain.bundle import DecisionStatus, parse_decisions


def test_decisions_are_read_one_per_line() -> None:
    lines = [
        json.dumps({"id": "api-shape", "summary": "Use an iterator API.", "status": "decided"}),
        "",
        json.dumps({"id": "error-type", "summary": "Result or panic?", "status": "open"}),
    ]
    decisions, problems = parse_decisions("\n".join(lines) + "\n")
    assert problems == []
    assert [(decision.id, decision.status) for decision in decisions] == [
        ("api-shape", DecisionStatus.DECIDED),
        ("error-type", DecisionStatus.OPEN),
    ]


def test_a_bad_line_and_a_repeated_decision_are_both_named() -> None:
    good = json.dumps({"id": "api-shape", "summary": "Use an iterator API.", "status": "decided"})
    decisions, problems = parse_decisions(f'{good}\n{{"id": "x"}}\n{good}\nnot json\n')
    assert len(decisions) == 2
    assert problems == [
        "decisions.jsonl line 2: summary: Field required; status: Field required",
        "decisions.jsonl line 4: Expecting value: line 1 column 1 (char 0)",
        "decisions.jsonl: decision api-shape appears twice",
    ]
