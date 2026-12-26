import json

from relay_domain.authoring import AUTHORING_MAX_BYTES, read_authoring, read_state

RECORD = {
    "schema_version": "1.0",
    "checks": 1,
    "guards": 0,
    "held_out_checks": 0,
    "check_lines": 3,
    "held_out_lines": 0,
}


def test_a_record_is_read() -> None:
    found = read_authoring(json.dumps(RECORD).encode())
    assert found is not None
    assert found.check_lines == 3


def test_an_oversize_record_is_not_read() -> None:
    padded = json.dumps(RECORD | {"drafting_usd": "1"}).encode() + b" " * AUTHORING_MAX_BYTES
    assert read_authoring(padded) is None


def test_an_unknown_field_is_not_read() -> None:
    assert read_authoring(json.dumps(RECORD | {"minutes": 4}).encode()) is None


def test_a_state_with_a_naive_time_is_not_read() -> None:
    state = {"schema_version": "1.0", "first_init_at": "2026-01-01T00:00:00", "inits": 1}
    assert read_state(json.dumps(state | {"scoped_proofs": 0}).encode()) is None
