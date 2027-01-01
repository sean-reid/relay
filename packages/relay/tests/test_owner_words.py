"""What the owner reads uses the words the run page uses, on both sides of the API."""

import ast
import importlib
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from relay_controller import messages
from relay_domain.words import VOCABULARY, internal_terms, outcome_words

ROOT = Path(__file__).resolve().parents[3]
# Modules whose every string the owner reads.
SENTENCE_MODULES = (
    "relay_cli.sentences",
    "relay_cloud.sentences",
    "relay_controller.sentences",
    "relay_lifecycle.sentences",
    "relay_publish.sentences",
    "relay_store.sentences",
)
# Sentences named in modules that also hold other strings.
NAMED = {
    "relay_api.budget": ("UNREAD",),
    "relay_controller.control": ("PAUSED", "RESUMED", "CANCEL_BLOCKER", "CANCEL_ATTEMPT"),
    "relay_controller.enduring": ("NOTICE_REASON", "REPEATED_REASON", "CRASHING_REASON"),
    "relay_controller.local": ("ACCEPTED",),
    "relay_controller.loop": ("CONTROL_REASON", "PUBLISH_REASON", "STUCK_REASON"),
    "relay_controller.questions": ("DROPPED", "STOP_NOTE", "KEPT_NOTE"),
    "relay_domain.deadline_stop": ("DEADLINE",),
    "relay_domain.escalation": ("NO_ESCALATION",),
    "relay_domain.review": ("REVIEW_REJECTED",),
    "relay_domain.scopes": ("BUDGETS",),
    "relay_store.summary": ("WAITING",),
    "relay_worker.provider_hold": (
        "AWAY_REASON",
        "REFUSED_REASON",
        "DENIED_REASON",
        "CAP_REASON",
        "LIMIT_REASON",
    ),
    "relay_worker.disk_hold": ("DISK_REASON", "SHORT_REASON"),
    "relay_worker.release_hold": ("RELEASE_REASON",),
    "relay_worker.script_hold": ("NOT_COVERED", "WORKED_BY_MODEL"),
}
# Text that stays although it holds a term, each with why.
ALLOWED = {
    "relay loop": "a command the owner types",
    # A check's detail and a review's failure line are compared between a task's attempts, so a
    # run in flight keeps the wording its earlier attempts stored.
    "the scan timed out on this candidate": "compared across attempts",
    "it is not on the controller's PATH": "compared across attempts",
    "the PATH the controller was started with": "compared across attempts",
    "the review rejected the candidate": "compared across attempts",
}


def literals(source: str) -> Iterator[str]:
    """Every string literal of a module, the literal parts of f-strings too, docstrings aside."""
    tree = ast.parse(source)
    documentation = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    keys = {id(key) for node in ast.walk(tree) if isinstance(node, ast.Dict) for key in node.keys}
    for node in ast.walk(tree):
        if (
            id(node) not in keys
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in documentation
        ):
            yield node.value


def flattened(value: object) -> Iterator[str]:
    if isinstance(value, str):
        # A scope's prefix such as "pool:" is data, not a sentence.
        if " " in value:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from flattened(item)
    else:
        assert isinstance(value, tuple), value
        for item in value:
            yield from flattened(item)


def templates() -> Iterator[tuple[str, str]]:
    for name in SENTENCE_MODULES:
        module = importlib.import_module(name)
        assert module.__file__ is not None
        for text in literals(Path(module.__file__).read_text()):
            yield name, text
    for name, constants in NAMED.items():
        module = importlib.import_module(name)
        for constant in constants:
            for text in flattened(getattr(module, constant)):
                yield f"{name}.{constant}", text
    for form in messages.FORMS:
        # A `{...}` slot names a value, not a word.
        for text in (form.title, form.body):
            yield f"messages.{form.prefix}", re.sub(r"\{\w+\}", "", text)
    for state, phrase in messages.STATE_PHRASES.items():
        yield f"messages.{state.value}", phrase


def terms_in(text: str) -> list[str]:
    for allowed in ALLOWED:
        text = text.replace(allowed, "")
    return internal_terms(text)


def test_no_sentence_the_owner_reads_holds_an_internal_term() -> None:
    found = [(where, terms_in(text), text) for where, text in templates() if terms_in(text)]
    assert not found, "say it in the words of relay_domain.words:\n" + "\n".join(map(str, found))


def test_the_templates_are_collected() -> None:
    assert len(list(templates())) > 100


def test_every_allowed_text_is_still_there() -> None:
    assert all(any(allowed in text for _, text in templates()) for allowed in ALLOWED)


@pytest.mark.parametrize(
    "text",
    ["the escalation pool is spent", "Candidates were fenced", "the loop.", "a check inconclusive"],
)
def test_a_term_is_found(text: str) -> None:
    assert terms_in(text)


@pytest.mark.parametrize(
    "text", ["candidate.json", "src/loop/main.py", "the header", "relay-loop", "restart relay loop"]
)
def test_a_name_or_a_path_is_left_alone(text: str) -> None:
    assert not terms_in(text)


def test_a_check_outcome_is_said_as_the_page_says_it() -> None:
    assert [outcome_words(o) for o in ("inconclusive", "environment_error", "failed")] == [
        "unclear",
        "could not run",
        "failed",
    ]


def test_the_dashboard_holds_the_same_words() -> None:
    page = (ROOT / "dashboard/src/runs/words.ts").read_text()
    block = re.search(r"export const VOCABULARY[^=]*= \{\n(.*?)\n\};", page, re.S)
    assert block is not None
    entry = re.compile(r'  (?:"([^"]+)"|(\w+)): "([^"]+)",')
    listed = [entry.fullmatch(line) for line in block[1].splitlines()]
    assert all(listed), block[1]
    assert {m[1] or m[2]: m[3] for m in listed if m} == dict(VOCABULARY)
