from datetime import UTC, datetime, timedelta

import litellm
import pytest

from relay_gateway.admission import AttemptBinding
from relay_gateway.credentials import CredentialStore, credential_hash
from relay_gateway.proxy_hooks import _provider_error_type

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _binding(attempt: str) -> AttemptBinding:
    return AttemptBinding(
        run_id="r1",
        task_id="lean-proof",
        attempt_id=attempt,
        month="2026-11",
        model="claude-sonnet-5-5",
        max_output_tokens=1_000,
    )


@pytest.mark.parametrize("token", ["", " ", "\t\n"])
def test_a_blank_token_never_resolves_even_when_registered(token: str) -> None:
    store = CredentialStore()
    store.issue(_binding("a1"), T0 + timedelta(hours=1), now=T0)
    store._bindings[credential_hash(token)] = (_binding("a1"), T0 + timedelta(hours=1))
    assert store.resolve(token, T0) is None


def test_issuing_a_longer_lived_credential_leaves_earlier_ones_valid() -> None:
    store = CredentialStore()
    first = store.issue(_binding("a1"), T0 + timedelta(hours=1), now=T0)
    second = store.issue(_binding("a2"), T0 + timedelta(hours=2), now=T0)
    assert store.resolve(first, T0 + timedelta(minutes=30)) == _binding("a1")
    assert store.resolve(second, T0 + timedelta(minutes=30)) == _binding("a2")


def test_a_credential_expires_and_is_pruned() -> None:
    store = CredentialStore()
    token = store.issue(_binding("a1"), T0 + timedelta(hours=1), now=T0)
    later = T0 + timedelta(hours=1)
    assert store.resolve(token, later) is None
    store.issue(_binding("a2"), later + timedelta(hours=1), now=later)
    assert len(store._bindings) == 1


def test_revoking_an_attempt_kills_only_its_credential() -> None:
    store = CredentialStore()
    first = store.issue(_binding("a1"), T0 + timedelta(hours=1), now=T0)
    second = store.issue(_binding("a2"), T0 + timedelta(hours=1), now=T0)
    store.revoke(_binding("a1").attempt_scope)
    assert store.resolve(first, T0) is None
    assert store.resolve(second, T0) == _binding("a2")


ENVELOPE = '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'


def _error(kind: type[Exception], message: str) -> Exception:
    return kind(message=message, llm_provider="anthropic", model="claude-sonnet-5-5")  # type: ignore[call-arg]


def test_a_provider_answer_is_recognized() -> None:
    error = _error(litellm.exceptions.InternalServerError, f"AnthropicError - {ENVELOPE}")
    assert str(error).startswith("litellm.InternalServerError: AnthropicError - ")
    assert _provider_error_type(error) == "overloaded_error"


@pytest.mark.parametrize(
    "error",
    [
        _error(litellm.exceptions.Timeout, f"AnthropicError - {ENVELOPE}"),
        _error(litellm.exceptions.APIConnectionError, f"AnthropicError - {ENVELOPE}"),
        _error(
            litellm.exceptions.InternalServerError, f"AnthropicError - upstream said {ENVELOPE}"
        ),
        _error(litellm.exceptions.InternalServerError, f"AnthropicError - {ENVELOPE} and more"),
        _error(litellm.exceptions.InternalServerError, 'AnthropicError - {"type":"message"}'),
        RuntimeError(f"litellm.InternalServerError: AnthropicError - {ENVELOPE}"),
        None,
    ],
)
def test_anything_else_is_not_taken_as_a_provider_answer(error: object) -> None:
    assert _provider_error_type(error) is None
