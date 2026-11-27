import hashlib
import hmac
import json
import threading
import time
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from idp_fixture import (
    CLIENT_ID,
    DROP,
    EMAIL,
    KID,
    OTHER_KEY,
    SIGNING_KEY,
    SUB,
    FakeIdp,
    b64,
    sign,
)

from relay_auth import verify
from relay_auth.verify import CLOCK_SKEW_SECONDS, TokenError, Verifier


def claims(idp: FakeIdp, use: str = "access", **changes: Any) -> dict[str, Any]:
    now = int(time.time())
    base: dict[str, Any] = {
        "iss": idp.issuer,
        "sub": SUB,
        "iat": now,
        "exp": now + 3600,
        "token_use": use,
    }
    base.update({"client_id": CLIENT_ID} if use == "access" else {"aud": CLIENT_ID, "email": EMAIL})
    return {**base, **changes}


def check(idp: FakeIdp, token: str, use: str = "access") -> dict[str, Any]:
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    if use == "access":
        return verifier.access(token, time.time())
    return verifier.identity(token, time.time(), None)


def unsigned(payload: dict[str, Any], algorithm: str, signature: str = "") -> str:
    head = b64(json.dumps({"alg": algorithm, "kid": KID}).encode())
    return f"{head}.{b64(json.dumps(payload).encode())}.{signature}"


def test_a_signed_access_and_id_token_pass(idp: FakeIdp) -> None:
    assert check(idp, sign(claims(idp)))["sub"] == SUB
    assert check(idp, sign(claims(idp, "id")), "id")["email"] == EMAIL


def test_the_none_algorithm_is_refused(idp: FakeIdp) -> None:
    for name in ("none", "None", "NONE"):
        with pytest.raises(TokenError, match="RS256"):
            check(idp, unsigned(claims(idp), name, "AAAA"))
        with pytest.raises(TokenError, match="not a JWT"):
            check(idp, unsigned(claims(idp), name))
    assert idp.jwks_requests == 0


def test_a_symmetric_algorithm_keyed_with_the_public_key_is_refused(idp: FakeIdp) -> None:
    public = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    head = b64(json.dumps({"alg": "HS256", "kid": KID}).encode())
    body = f"{head}.{b64(json.dumps(claims(idp)).encode())}"
    mac = hmac.new(public, body.encode(), hashlib.sha256).digest()
    with pytest.raises(TokenError, match="RS256"):
        check(idp, f"{body}.{b64(mac)}")


def test_another_rsa_algorithm_is_refused(idp: FakeIdp) -> None:
    with pytest.raises(TokenError, match="RS256"):
        check(idp, sign(claims(idp), header={"alg": "RS512"}))


def test_a_token_signed_with_another_key_is_refused(idp: FakeIdp) -> None:
    with pytest.raises(TokenError, match="signature"):
        check(idp, sign(claims(idp), key=OTHER_KEY))


def test_a_tampered_payload_is_refused(idp: FakeIdp) -> None:
    head, _, signature = sign(claims(idp)).split(".")
    forged = b64(json.dumps(claims(idp, sub="somebody-else")).encode())
    with pytest.raises(TokenError, match="signature"):
        check(idp, f"{head}.{forged}.{signature}")


def test_the_key_is_chosen_by_kid(idp: FakeIdp) -> None:
    idp.published_keys = {"key-0": OTHER_KEY, KID: SIGNING_KEY}
    assert check(idp, sign(claims(idp)))
    with pytest.raises(TokenError, match="signature"):
        check(idp, sign(claims(idp), header={"kid": "key-0"}))
    assert check(idp, sign(claims(idp), key=OTHER_KEY, header={"kid": "key-0"}))


def test_an_unpublished_or_missing_kid_is_refused(idp: FakeIdp) -> None:
    with pytest.raises(TokenError, match="does not publish"):
        check(idp, sign(claims(idp), header={"kid": "ghost"}))
    with pytest.raises(TokenError, match="names no signing key"):
        check(idp, sign(claims(idp), header={"kid": DROP}))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"iss": "https://elsewhere.example"}, "another issuer"),
        ({"token_use": "id"}, "not an access token"),
        ({"client_id": "someone-elses-client"}, "another client"),
        ({"exp": DROP}, "no expiry"),
        ({"exp": "soon"}, "no expiry"),
        ({"exp": int(time.time()) - CLOCK_SKEW_SECONDS - 5}, "expired"),
        ({"nbf": int(time.time()) + 86400}, "not valid yet"),
        ({"sub": DROP}, "no subject"),
    ],
)
def test_bad_access_claims_are_refused(idp: FakeIdp, change: dict[str, Any], message: str) -> None:
    with pytest.raises(TokenError, match=message):
        check(idp, sign(claims(idp, **change)))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"aud": "someone-elses-client"}, "another client"),
        ({"aud": DROP}, "another client"),
        ({"aud": [CLIENT_ID, "other"]}, "another client"),
        ({"token_use": "access"}, "not an id token"),
        ({"iss": "https://elsewhere.example"}, "another issuer"),
    ],
)
def test_bad_id_claims_are_refused(idp: FakeIdp, change: dict[str, Any], message: str) -> None:
    with pytest.raises(TokenError, match=message):
        check(idp, sign(claims(idp, "id", **change)), "id")


def test_a_multi_audience_id_token_needs_a_matching_azp(idp: FakeIdp) -> None:
    token = sign(claims(idp, "id", aud=[CLIENT_ID, "other"], azp=CLIENT_ID))
    assert check(idp, token, "id")


def test_the_nonce_must_equal_the_one_sent(idp: FakeIdp) -> None:
    token = sign(claims(idp, "id", nonce="sent"))
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    assert verifier.identity(token, time.time(), "sent")
    for wrong in ("other", ""):
        with pytest.raises(TokenError, match="nonce"):
            verifier.identity(token, time.time(), wrong)
    with pytest.raises(TokenError, match="nonce"):
        verifier.identity(sign(claims(idp, "id")), time.time(), "sent")


def test_expiry_is_checked_with_a_stated_skew(idp: FakeIdp) -> None:
    assert CLOCK_SKEW_SECONDS == 60
    now = int(time.time())
    assert check(idp, sign(claims(idp, exp=now - 30)))
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    token = sign(claims(idp, exp=now + 100))
    assert verifier.access(token, now + 100 + CLOCK_SKEW_SECONDS - 1)
    with pytest.raises(TokenError, match="expired"):
        verifier.access(token, now + 100 + CLOCK_SKEW_SECONDS)


@pytest.mark.parametrize("token", ["", "a.b", "a.b.c.d", "!!!.!!!.!!!", "e30.e30.e30"])
def test_malformed_tokens_are_refused(idp: FakeIdp, token: str) -> None:
    with pytest.raises(TokenError):
        check(idp, token)


def test_the_jwks_is_fetched_once_and_cached(idp: FakeIdp) -> None:
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    for _ in range(3):
        verifier.access(sign(claims(idp)), time.time())
    verifier.identity(sign(claims(idp, "id")), time.time(), None)
    assert idp.jwks_requests == 1


def test_an_unknown_kid_refetches_once_when_the_cache_is_old_enough(
    idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    verifier.access(sign(claims(idp)), time.time())
    idp.published_keys = {KID: SIGNING_KEY, "key-2": OTHER_KEY}
    rotated = sign(claims(idp), key=OTHER_KEY, header={"kid": "key-2"})
    with pytest.raises(TokenError, match="does not publish"):
        verifier.access(rotated, time.time())
    assert idp.jwks_requests == 1
    monkeypatch.setattr(verify, "JWKS_RETRY_SECONDS", -1)
    assert verifier.access(rotated, time.time())
    assert idp.jwks_requests == 2


def test_a_failed_jwks_fetch_is_an_error(idp: FakeIdp) -> None:
    idp.jwks_status = 500
    with pytest.raises(TokenError, match="HTTP 500"):
        check(idp, sign(claims(idp)))


def test_the_jwks_is_never_fetched_from_a_url_in_the_token(idp: FakeIdp) -> None:
    with FakeIdp() as attacker:
        forged = sign(
            claims(idp),
            key=OTHER_KEY,
            header={"jku": f"{attacker.issuer}/.well-known/jwks.json", "x5u": attacker.url},
        )
        attacker.published_keys = {KID: OTHER_KEY}
        with pytest.raises(TokenError, match="signature"):
            check(idp, forged)
        assert attacker.jwks_requests == 0


def test_a_short_rsa_key_is_not_trusted(idp: FakeIdp) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    weak = rsa.generate_private_key(65537, 1024)
    idp.published_keys = {KID: weak}
    token = sign(claims(idp), key=weak)
    with pytest.raises(TokenError, match="does not publish"):
        check(idp, token)


def segments(token: str) -> list[str]:
    return token.split(".")


@pytest.mark.parametrize(
    "mangle",
    [
        lambda head, body, sig: (head + "=", body, sig),
        lambda head, body, sig: (head, body + "==", sig),
        lambda head, body, sig: (head, body, sig + "="),
        lambda head, body, sig: (head, body, sig + "!"),
        lambda head, body, sig: (head + " ", body, sig),
        lambda head, body, sig: (head, body.replace("e", "+", 1), sig),
        lambda head, body, sig: (head, body.replace("e", "/", 1), sig),
        lambda head, body, sig: (head, "\n" + body, sig),
        lambda head, body, sig: (head, body, ""),
    ],
)
def test_segments_must_be_plain_unpadded_base64url(idp: FakeIdp, mangle: Any) -> None:
    head, body, signature = segments(sign(claims(idp)))
    with pytest.raises(TokenError):
        check(idp, ".".join(mangle(head, body, signature)))


def raw_token(idp: FakeIdp, header: str, payload: str) -> str:
    signing_input = f"{b64(header.encode())}.{b64(payload.encode())}"
    signature = SIGNING_KEY.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{b64(signature)}"


def good_payload(idp: FakeIdp, **extra: Any) -> str:
    return json.dumps(claims(idp, **extra))


GOOD_HEADER = json.dumps({"alg": "RS256", "kid": KID})


def test_the_same_token_built_by_hand_passes(idp: FakeIdp) -> None:
    assert check(idp, raw_token(idp, GOOD_HEADER, good_payload(idp)))


@pytest.mark.parametrize(
    "header",
    [
        '{"alg": "RS256", "kid": "key-1", "kid": "key-1"}',
        '{"alg": "RS256", "alg": "none", "kid": "key-1"}',
        '{"alg": "RS256", "kid": "key-1", "crit": ["exp"]}',
        '{"alg": "RS256", "kid": "key-1", "crit": []}',
        '{"alg": "RS256", "kid": "key-1", "x": NaN}',
        "[]",
    ],
)
def test_headers_with_repeats_constants_or_crit_are_refused(idp: FakeIdp, header: str) -> None:
    with pytest.raises(TokenError):
        check(idp, raw_token(idp, header, good_payload(idp)))


@pytest.mark.parametrize(
    "payload",
    [
        '{{"iss": "{iss}", "sub": "a", "sub": "b", "exp": 9999999999, "token_use": "access", '
        '"client_id": "cli-client-123"}}',
        '{{"iss": "{iss}", "sub": "a", "exp": NaN, "token_use": "access", '
        '"client_id": "cli-client-123"}}',
        '{{"iss": "{iss}", "sub": "a", "exp": Infinity, "token_use": "access", '
        '"client_id": "cli-client-123"}}',
        '{{"iss": "{iss}", "sub": "a", "exp": -Infinity, "token_use": "access", '
        '"client_id": "cli-client-123"}}',
        '{{"iss": "{iss}", "sub": "a", "exp": 1e999, "token_use": "access", '
        '"client_id": "cli-client-123"}}',
        "[]",
    ],
)
def test_payloads_with_repeats_or_non_finite_numbers_are_refused(
    idp: FakeIdp, payload: str
) -> None:
    with pytest.raises(TokenError):
        check(idp, raw_token(idp, GOOD_HEADER, payload.format(iss=idp.issuer)))


BAD_TIMES = [
    (claim, value)
    for claim in ("exp", "nbf", "iat")
    for value in (True, False, "12", None, [1], {"a": 1})
    if claim == "exp" or value is not None
]


@pytest.mark.parametrize(("claim", "value"), BAD_TIMES)
def test_time_claims_must_be_real_numbers(idp: FakeIdp, claim: str, value: Any) -> None:
    with pytest.raises(TokenError):
        check(idp, sign(claims(idp, **{claim: value})))


def test_a_token_issued_further_ahead_than_the_skew_is_refused(idp: FakeIdp) -> None:
    now = int(time.time())
    assert check(idp, sign(claims(idp, iat=now + CLOCK_SKEW_SECONDS - 10)))
    with pytest.raises(TokenError, match="issued in the future"):
        check(idp, sign(claims(idp, iat=now + CLOCK_SKEW_SECONDS + 60)))


def test_a_redirect_from_the_jwks_endpoint_is_refused(idp: FakeIdp) -> None:
    idp.redirect_jwks = True
    with pytest.raises(TokenError, match="HTTP 307"):
        check(idp, sign(claims(idp)))
    assert idp.followed == []


def test_the_jwks_is_read_only_up_to_the_cap(idp: FakeIdp) -> None:
    idp.flood_jwks = 50_000_000
    with pytest.raises(TokenError, match="larger than"):
        check(idp, sign(claims(idp)))


@pytest.mark.parametrize(
    "override", [{"alg": "RS384"}, {"alg": "HS256"}, {"use": "enc"}, {"kty": "EC"}]
)
def test_a_jwks_entry_that_does_not_fit_is_ignored(idp: FakeIdp, override: dict[str, Any]) -> None:
    idp.jwks_entry_overrides = override
    with pytest.raises(TokenError, match="does not publish"):
        check(idp, sign(claims(idp)))


def test_a_jwks_entry_without_alg_or_use_still_serves(idp: FakeIdp) -> None:
    idp.jwks_entry_overrides = {"alg": DROP, "use": DROP}
    assert check(idp, sign(claims(idp)))


def test_a_jwks_with_repeated_members_is_refused(idp: FakeIdp) -> None:
    idp.jwks_raw = b'{"keys": [], "keys": []}'
    with pytest.raises(TokenError, match="not JSON"):
        check(idp, sign(claims(idp)))


@pytest.mark.parametrize("claim", ["exp", "nbf", "iat"])
@pytest.mark.parametrize(
    "raw",
    ["1" + "0" * 400, "100000000000000000000", "-1" + "0" * 400, "253402300800", "-1", "1e999"],
)
def test_out_of_range_timestamps_are_refused_without_overflow(
    idp: FakeIdp, claim: str, raw: str
) -> None:
    text = json.dumps(claims(idp, **{claim: "@@"})).replace('"@@"', raw)
    with pytest.raises(TokenError):
        check(idp, raw_token(idp, GOOD_HEADER, text))


def test_a_timestamp_at_the_edge_of_the_range_is_accepted(idp: FakeIdp) -> None:
    assert check(idp, sign(claims(idp, exp=253402300799)))


@pytest.mark.parametrize("segment", ["header", "payload"])
def test_invalid_utf8_in_a_segment_is_refused(idp: FakeIdp, segment: str) -> None:
    bad = b'{"alg": "RS256", "kid": "key-1", "x": "\xff"}'
    good_header, good_body = GOOD_HEADER.encode(), good_payload(idp).encode()
    header, body = (bad, good_body) if segment == "header" else (good_header, bad)
    signing_input = f"{b64(header)}.{b64(body)}"
    signature = SIGNING_KEY.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    with pytest.raises(TokenError, match="not a JWT"):
        check(idp, f"{signing_input}.{b64(signature)}")


def test_invalid_utf8_in_the_jwks_is_refused(idp: FakeIdp) -> None:
    idp.jwks_raw = b'{"keys": [], "x": "\xff"}'
    with pytest.raises(TokenError, match="not JSON"):
        check(idp, sign(claims(idp)))


def test_a_compressed_jwks_is_refused(idp: FakeIdp) -> None:
    idp.gzip_jwks = True
    with pytest.raises(TokenError, match="gzip encoded"):
        check(idp, sign(claims(idp)))


def test_a_failed_key_fetch_is_not_repeated_within_the_retry_interval(idp: FakeIdp) -> None:
    idp.jwks_status = 500
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    for kid in ("key-1", "random-1", "random-2"):
        with pytest.raises(TokenError):
            verifier.access(sign(claims(idp), header={"kid": kid}), time.time())
    assert idp.jwks_requests == 1


def test_keys_are_fetched_again_once_the_retry_interval_has_passed(
    idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    idp.jwks_status = 500
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    with pytest.raises(TokenError):
        verifier.access(sign(claims(idp)), time.time())
    started = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: started + verify.JWKS_RETRY_SECONDS + 1)
    idp.jwks_status = 200
    assert verifier.access(sign(claims(idp)), time.time())["sub"] == SUB
    assert idp.jwks_requests == 2


def test_concurrent_first_requests_wait_for_the_one_key_fetch(idp: FakeIdp) -> None:
    verifier = Verifier(idp.issuer, (CLIENT_ID,))
    token = sign(claims(idp))
    barrier = threading.Barrier(8)
    results: list[str] = []

    def verify_once() -> None:
        barrier.wait()
        results.append(verifier.access(token, time.time())["sub"])

    threads = [threading.Thread(target=verify_once) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [SUB] * 8
    assert idp.jwks_requests == 1
