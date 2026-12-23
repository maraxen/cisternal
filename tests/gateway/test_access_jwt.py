"""FR-2: every Cloudflare Access check, one test per reason string in praxia's access.rs.

No test touches the network. Keys are generated in memory for this module only (test-only, never
used outside it), and the JWKS fetch is a fake that returns the public half through the production
``parse_jwks``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Iterable
from typing import Any

import pytest
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey

from cisternal.gateway import access as access_mod
from cisternal.gateway.access import (
    FORBIDDEN,
    AccessAuthorizer,
    AccessRefused,
    AccessVerifier,
    JwksFetchError,
    KeyServerUnavailable,
    Refusal,
    build_access_authorizer,
    parse_jwks,
)
from cisternal.gateway.config import AccessSpec, ConfigError, parse_config, require_access
from cisternal.gateway.server import Gateway, build_app, make_server
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_config

HOSTNAME = "tools.praxia.systems"
TEAM_DOMAIN = "praxia-test.cloudflareaccess.com"
AUDIENCE = "aud-tag-test-0123456789abcdef"
ISSUER = f"https://{TEAM_DOMAIN}"
ALLOWED_EMAIL = "owner@example.org"
NOW = 1_800_000_000
TOKEN_HEADER = b"cf-access-jwt-assertion"


class FakeClock:
    """A monotonic clock the cache tests can advance."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeJwks:
    """Injected JWKS fetch. Counts calls; ``error`` makes the next fetches fail."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.calls = 0
        self.error: str | None = None

    def __call__(self) -> dict[str, RSAKey]:
        self.calls += 1
        if self.error is not None:
            raise JwksFetchError(self.error)
        return parse_jwks(self.document)


@pytest.fixture(scope="module")
def private_keys() -> dict[str, RSAKey]:
    """Two RSA-2048 keys, generated in memory for this module only."""
    return {
        kid: RSAKey.generate_key(2048, {"kid": kid, "alg": "RS256", "use": "sig"})
        for kid in ("test-key-1", "test-key-2")
    }


@pytest.fixture(scope="module")
def public_document(private_keys: dict[str, RSAKey]) -> dict[str, Any]:
    return {"keys": [key.as_dict(private=False) for key in private_keys.values()]}


def _spec(**overrides: Any) -> AccessSpec:
    fields: dict[str, Any] = {
        "team_domain": TEAM_DOMAIN,
        "audience": AUDIENCE,
        "policy_ids": (),
        "allowed_emails": (ALLOWED_EMAIL,),
    }
    fields.update(overrides)
    return AccessSpec(**fields)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _base_claims() -> dict[str, Any]:
    return {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "subject-0001",
        "exp": NOW + 600,
        "nbf": NOW - 10,
        "iat": NOW - 10,
        "email": ALLOWED_EMAIL,
        "type": "app",
    }


def sign(
    private_keys: dict[str, RSAKey],
    *,
    claims: dict[str, Any] | None = None,
    drop: Iterable[str] = (),
    kid: str | None = "test-key-1",
    signing_kid: str | None = None,
    alg: str = "RS256",
) -> str:
    """A token signed with ``signing_kid`` (default: the same key as ``kid``)."""
    payload = _base_claims()
    payload.update(claims or {})
    for name in drop:
        payload.pop(name)
    header: dict[str, Any] = {"alg": alg}
    if kid is not None:
        header["kid"] = kid
    # An unknown kid still signs with a real key, so only the kid lookup can refuse it.
    fallback = kid if kid in private_keys else "test-key-1"
    key = private_keys[signing_kid or fallback]
    return jwt.encode(header, payload, key)


def hs256_token(claims: dict[str, Any] | None = None) -> str:
    payload = _base_claims()
    payload.update(claims or {})
    secret = OctKey.import_key({"kty": "oct", "k": _b64(b"s" * 32)})
    return jwt.encode({"alg": "HS256", "kid": "test-key-1"}, payload, secret)


def raw_token(header: Any, payload: dict[str, Any] | None = None, signature: str = "") -> str:
    body = payload if payload is not None else _base_claims()
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(body).encode())}.{signature}"


def headers(
    *,
    host: str | list[str] | None = HOSTNAME,
    token: str | list[str] | None = None,
    extra: dict[bytes, list[bytes]] | None = None,
) -> dict[bytes, list[bytes]]:
    out: dict[bytes, list[bytes]] = {}
    if host is not None:
        out[b"host"] = [h.encode() for h in ([host] if isinstance(host, str) else host)]
    if token is not None:
        out[TOKEN_HEADER] = [t.encode() for t in ([token] if isinstance(token, str) else token)]
    if extra:
        out.update(extra)
    return out


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_verifier(
    fake: FakeJwks, clock: FakeClock | None = None, spec: Any = None
) -> AccessVerifier:
    return AccessVerifier(
        spec or _spec(),
        HOSTNAME,
        fetch=fake,
        clock=clock or FakeClock(),
        now=lambda: NOW,
    )


def verify(verifier: AccessVerifier, h: dict[bytes, list[bytes]], now: int = NOW) -> Any:
    return run(verifier.verify_headers_at(h, now))


def refused_reason(verifier: AccessVerifier, h: dict[bytes, list[bytes]]) -> str:
    with pytest.raises(AccessRefused) as info:
        verify(verifier, h)
    return info.value.reason


@pytest.fixture
def fake(public_document: dict[str, Any]) -> FakeJwks:
    return FakeJwks(public_document)


@pytest.fixture
def verifier(fake: FakeJwks) -> AccessVerifier:
    return make_verifier(fake)


# --- Host and the single Cf-Access-Jwt-Assertion header ------------------------------------


def test_valid_person_jwt_is_accepted(private_keys, verifier) -> None:
    identity = verify(verifier, headers(token=sign(private_keys)))
    assert identity.kind == "email"
    assert identity.subject == ALLOWED_EMAIL
    assert identity.jwt_sub == "subject-0001"


def test_host_comparison_is_case_insensitive(private_keys, verifier) -> None:
    identity = verify(verifier, headers(host="TOOLS.praxia.systems", token=sign(private_keys)))
    assert identity.subject == ALLOWED_EMAIL


def test_authorization_and_identity_headers_are_ignored(private_keys, verifier) -> None:
    extra = {
        b"authorization": [b"Bearer not-a-jwt"],
        b"cf-access-authenticated-user-email": [b"someone-else@example.org"],
    }
    identity = verify(verifier, headers(token=sign(private_keys), extra=extra))
    assert identity.subject == ALLOWED_EMAIL


def test_missing_host(private_keys, verifier) -> None:
    assert refused_reason(verifier, headers(host=None, token=sign(private_keys))) == (
        "missing_or_duplicate_host"
    )


def test_duplicate_host(private_keys, verifier) -> None:
    h = headers(host=[HOSTNAME, HOSTNAME], token=sign(private_keys))
    assert refused_reason(verifier, h) == "missing_or_duplicate_host"


def test_host_mismatch(private_keys, verifier) -> None:
    h = headers(host="evil.example.org", token=sign(private_keys))
    assert refused_reason(verifier, h) == "host_mismatch"


def test_missing_jwt(verifier) -> None:
    assert refused_reason(verifier, headers()) == "missing_or_duplicate_jwt"


def test_duplicate_jwt(private_keys, verifier) -> None:
    token = sign(private_keys)
    h = headers(token=[token, token])
    assert refused_reason(verifier, h) == "missing_or_duplicate_jwt"


def test_empty_jwt(verifier) -> None:
    assert refused_reason(verifier, headers(token="")) == "empty_jwt"


# --- JWS header: alg, kid, and the key lookup ----------------------------------------------


def test_hs256_is_unsupported_alg(verifier) -> None:
    assert refused_reason(verifier, headers(token=hs256_token())) == "unsupported_alg"


def test_alg_none_is_malformed_as_in_jsonwebtoken(verifier) -> None:
    # Deviation from the brief: jsonwebtoken 9.3.1 has no `none` algorithm, so access.rs refuses
    # the header while parsing it (malformed_jwt_header), before any alg check.
    token = raw_token({"alg": "none", "kid": "test-key-1"})
    assert refused_reason(verifier, headers(token=token)) == "malformed_jwt_header"


def test_other_known_non_rs256_alg_is_unsupported(verifier) -> None:
    token = raw_token({"alg": "PS256", "kid": "test-key-1"})
    assert refused_reason(verifier, headers(token=token)) == "unsupported_alg"


@pytest.mark.parametrize("kid_header", [{"alg": "RS256"}, {"alg": "RS256", "kid": ""}])
def test_missing_or_empty_kid(verifier, kid_header: dict[str, Any]) -> None:
    assert refused_reason(verifier, headers(token=raw_token(kid_header))) == "missing_kid"


def test_whitespace_kid_is_missing(verifier) -> None:
    token = raw_token({"alg": "RS256", "kid": "   "})
    assert refused_reason(verifier, headers(token=token)) == "missing_kid"


def test_unknown_kid(private_keys, verifier) -> None:
    token = sign(private_keys, kid="no-such-key")
    assert refused_reason(verifier, headers(token=token)) == "unknown_kid"


@pytest.mark.parametrize(
    "token",
    [
        "not-a-jwt",
        "a.b",
        "!!!.e30.",
        raw_token(["alg", "RS256"]),
        raw_token({"alg": "RS256", "kid": 7}),
    ],
)
def test_malformed_header(verifier, token: str) -> None:
    assert refused_reason(verifier, headers(token=token)) == "malformed_jwt_header"


def test_deeply_nested_header_is_malformed_not_a_crash(verifier) -> None:
    # json.loads raises RecursionError on this; it must be a 401 refusal, not an uncaught 500.
    deep = b'{"alg":"RS256","kid":"test-key-1","a":' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    token = f"{_b64(deep)}.{_b64(b'{}')}.c2ln"
    assert refused_reason(verifier, headers(token=token)) == "malformed_jwt_header"


def test_team_domain_is_normalised_for_issuer_and_certs() -> None:
    # config.py:271 once validated the team domain and kept the raw value. A wrong-case or padded
    # domain then built the wrong issuer and certificate URL. Both must use the normalised form.
    raw = {
        "server": {"host": "127.0.0.1", "port": 8765, "hostname": HOSTNAME},
        "access": {
            "team_domain": "  Praxia-Test.CloudflareAccess.com ",
            "audience": AUDIENCE,
            "allowed_emails": [ALLOWED_EMAIL],
        },
    }
    config = parse_config(raw)
    assert config.access.team_domain == "praxia-test.cloudflareaccess.com"
    assert access_mod.jwks_url(config.access) == f"{ISSUER}/cdn-cgi/access/certs"


# --- Signature and the required claims -----------------------------------------------------


def test_signature_from_another_key_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, kid="test-key-1", signing_kid="test-key-2")
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


@pytest.mark.parametrize("claim", ["exp", "nbf", "iat", "iss", "aud", "sub"])
def test_missing_required_claim(private_keys, verifier, claim: str) -> None:
    token = sign(private_keys, drop=[claim])
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


def test_wrong_issuer(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iss": "https://evil.example.org"})
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


def test_wrong_audience(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"aud": "someone-elses-app"})
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


def test_audience_as_array_containing_ours_is_accepted(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"aud": ["other-app", AUDIENCE]})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL


def test_audience_array_without_ours_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"aud": ["other-app"]})
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


def test_string_where_a_number_belongs_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"exp": str(NOW + 600)})
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


def test_boolean_where_a_number_belongs_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iat": True})
    assert refused_reason(verifier, headers(token=token)) == "invalid_signature_or_claims"


# --- Time bounds: skew and time left on the token -----------------------------------------


def test_exp_at_the_skew_boundary_is_accepted(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"exp": NOW - 60, "iat": NOW - 600})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL


def test_expired(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"exp": NOW - 61, "iat": NOW - 700})
    assert refused_reason(verifier, headers(token=token)) == "expired"


def test_nbf_at_the_skew_boundary_is_accepted(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"nbf": NOW + 60})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL


def test_not_before_future(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"nbf": NOW + 61})
    assert refused_reason(verifier, headers(token=token)) == "not_before_future"


def test_iat_future(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iat": NOW + 61, "nbf": NOW - 10})
    assert refused_reason(verifier, headers(token=token)) == "iat_future"


def test_iat_seven_days_old_with_short_remaining_life_is_accepted(private_keys, verifier) -> None:
    # Cloudflare Access Managed OAuth keeps iat at the first sign-in; each refresh moves exp.
    token = sign(private_keys, claims={"iat": NOW - 7 * 86400, "exp": NOW + 900})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL


def test_two_hours_of_life_left_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iat": NOW, "exp": NOW + 7200})
    assert refused_reason(verifier, headers(token=token)) == "lifetime_exceeded"


def test_remaining_life_at_the_limit_plus_skew_is_accepted(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iat": NOW, "exp": NOW + 3600 + 60})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL


def test_remaining_life_just_over_the_limit_plus_skew_is_refused(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"iat": NOW, "exp": NOW + 3600 + 61})
    assert refused_reason(verifier, headers(token=token)) == "lifetime_exceeded"


def test_exp_before_iat_is_lifetime_exceeded(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"exp": NOW - 20, "iat": NOW - 10})
    assert refused_reason(verifier, headers(token=token)) == "lifetime_exceeded"


# --- Identity claims -----------------------------------------------------------------------


def test_both_identity_claims(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"common_name": "svc-token-1"})
    assert refused_reason(verifier, headers(token=token)) == "both_identity_claims"


def test_missing_identity_claim(private_keys, verifier) -> None:
    token = sign(private_keys, drop=["email"])
    assert refused_reason(verifier, headers(token=token)) == "missing_identity_claim"


def test_common_name_only_is_a_service_token(private_keys, verifier) -> None:
    token = sign(private_keys, drop=["email"], claims={"common_name": "svc-token-1"})
    assert refused_reason(verifier, headers(token=token)) == "service_token_not_enabled"


@pytest.mark.parametrize("token_type", ["service", None])
def test_token_type_must_be_app(private_keys, verifier, token_type: Any) -> None:
    claims = {"type": token_type}
    drop = [] if token_type is not None else ["type"]
    token = sign(private_keys, claims=claims, drop=drop)
    assert refused_reason(verifier, headers(token=token)) == "invalid_token_type"


@pytest.mark.parametrize("email", ["", "owner @example.org", "owner\t@example.org"])
def test_invalid_email(private_keys, verifier, email: str) -> None:
    token = sign(private_keys, claims={"email": email})
    assert refused_reason(verifier, headers(token=token)) == "invalid_email"


def test_policy_id_mismatch(private_keys, public_document) -> None:
    v = make_verifier(FakeJwks(public_document), spec=_spec(policy_ids=("policy-a",)))
    token = sign(private_keys, claims={"policy_id": "policy-b"})
    assert refused_reason(v, headers(token=token)) == "policy_id_mismatch"


def test_policy_id_missing_when_allowlist_is_set(private_keys, public_document) -> None:
    v = make_verifier(FakeJwks(public_document), spec=_spec(policy_ids=("policy-a",)))
    assert refused_reason(v, headers(token=sign(private_keys))) == "policy_id_mismatch"


def test_policy_id_match_is_accepted(private_keys, public_document) -> None:
    v = make_verifier(FakeJwks(public_document), spec=_spec(policy_ids=("policy-a",)))
    token = sign(private_keys, claims={"policy_id": "policy-a"})
    assert verify(v, headers(token=token)).subject == ALLOWED_EMAIL


@pytest.mark.parametrize("sub", ["", "   "])
def test_blank_sub_is_missing_sub(private_keys, verifier, sub: str) -> None:
    token = sign(private_keys, claims={"sub": sub})
    assert refused_reason(verifier, headers(token=token)) == "missing_sub"


def test_email_is_lowercased_with_no_plus_folding(private_keys, verifier) -> None:
    token = sign(private_keys, claims={"email": "Owner@Example.ORG"})
    assert verify(verifier, headers(token=token)).subject == ALLOWED_EMAIL
    plus = sign(private_keys, claims={"email": "owner+x@example.org"})
    assert verify(verifier, headers(token=plus)).subject == "owner+x@example.org"


# --- Allowlist (403) and key-server outage (503) through the authorizer --------------------


def _scope(h: dict[bytes, list[bytes]], path: str = "/mcp") -> dict[str, Any]:
    pairs = [(name, value) for name, values in h.items() for value in values]
    return {"type": "http", "method": "POST", "path": path, "headers": pairs}


def decide(authorizer: AccessAuthorizer, h: dict[bytes, list[bytes]]) -> Refusal | None:
    return run(authorizer(_scope(h)))


def test_valid_jwt_for_an_unlisted_email_is_403(private_keys, verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    token = sign(private_keys, claims={"email": "stranger@example.org"})
    assert decide(authorizer, headers(token=token)) == FORBIDDEN


def test_plus_address_is_not_the_allowed_owner(private_keys, verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    token = sign(private_keys, claims={"email": "owner+alias@example.org"})
    assert decide(authorizer, headers(token=token)) == FORBIDDEN


def test_valid_jwt_for_an_allowed_email_passes(private_keys, verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    assert decide(authorizer, headers(token=sign(private_keys))) is None


def test_bad_jwt_through_the_authorizer_is_401(verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    assert decide(authorizer, headers()) == Refusal(401, "unauthorized", "missing_or_duplicate_jwt")


def test_cold_cache_and_failed_fetch_is_503(private_keys, fake, verifier) -> None:
    fake.error = "request_error"
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    refusal = decide(authorizer, headers(token=sign(private_keys)))
    assert refusal is not None and refusal.status == 503


def test_cold_start_failure_is_cooled_down_without_refetching(private_keys, fake) -> None:
    fake.error = "request_error"
    verifier = make_verifier(fake)
    for _ in range(3):
        with pytest.raises(KeyServerUnavailable):
            verify(verifier, headers(token=sign(private_keys)))
    assert fake.calls == 1


def test_stale_cache_over_one_hour_with_failed_fetch_is_503(private_keys, fake) -> None:
    clock = FakeClock()
    verifier = make_verifier(fake, clock=clock)
    verify(verifier, headers(token=sign(private_keys)))
    clock.t += 3601
    fake.error = "non_success_status"
    with pytest.raises(KeyServerUnavailable):
        verify(verifier, headers(token=sign(private_keys)))


def test_known_kid_survives_a_failed_refetch_within_one_hour(private_keys, fake) -> None:
    clock = FakeClock()
    verifier = make_verifier(fake, clock=clock)
    verify(verifier, headers(token=sign(private_keys)))
    clock.t += 3000
    fake.error = "request_error"
    assert verify(verifier, headers(token=sign(private_keys))).subject == ALLOWED_EMAIL
    assert fake.calls == 1


def test_unknown_kid_with_failed_refetch_within_one_hour_is_401(private_keys, fake) -> None:
    clock = FakeClock()
    verifier = make_verifier(fake, clock=clock)
    verify(verifier, headers(token=sign(private_keys)))
    clock.t += 3000
    fake.error = "request_error"
    h = headers(token=sign(private_keys, kid="no-such-key"))
    assert refused_reason(verifier, h) == "unknown_kid"


def test_unknown_kid_inside_cooldown_does_not_refetch(private_keys, fake) -> None:
    clock = FakeClock()
    verifier = make_verifier(fake, clock=clock)
    verify(verifier, headers(token=sign(private_keys)))
    clock.t += 10
    unknown = headers(token=sign(private_keys, kid="no-such-key"))
    assert refused_reason(verifier, unknown) == "unknown_kid"
    assert fake.calls == 1
    clock.t += 61
    assert refused_reason(verifier, unknown) == "unknown_kid"
    assert fake.calls == 2


def test_rotated_key_is_picked_up_after_the_cooldown(private_keys, fake, public_document) -> None:
    by_kid = {k["kid"]: k for k in public_document["keys"]}
    clock = FakeClock()
    fake.document = {"keys": [by_kid["test-key-1"]]}
    verifier = make_verifier(fake, clock=clock)
    verify(verifier, headers(token=sign(private_keys, kid="test-key-1")))
    fake.document = {"keys": [by_kid["test-key-2"]]}
    clock.t += 61
    assert verify(verifier, headers(token=sign(private_keys, kid="test-key-2"))).subject
    assert fake.calls == 2
    old = headers(token=sign(private_keys, kid="test-key-1"))
    assert refused_reason(verifier, old) == "unknown_kid"


def test_parse_jwks_keeps_only_rsa_keys_with_a_kid() -> None:
    doc = {
        "keys": [
            {"kty": "EC", "kid": "ec-key", "crv": "P-256", "x": "AA", "y": "AA"},
            {"kty": "RSA", "kid": "   ", "n": "AQAB", "e": "AQAB"},
        ]
    }
    with pytest.raises(JwksFetchError) as info:
        parse_jwks(doc)
    assert info.value.reason == "empty_rsa_jwks"


# --- Logging: the token never reaches a log record -----------------------------------------


def test_token_string_never_appears_in_logs(private_keys, fake, caplog) -> None:
    authorizer = AccessAuthorizer(make_verifier(fake), (ALLOWED_EMAIL,))
    good = sign(private_keys)
    bad = sign(private_keys, claims={"iss": "https://evil.example.org"})
    stranger = sign(private_keys, claims={"email": "stranger@example.org"})
    cold = sign(private_keys, kid="no-such-key")
    garbage = "not-a-jwt"
    caplog.set_level(logging.DEBUG)
    # The passing request runs first, so the cache is warm before the fetch fails below.
    assert decide(authorizer, headers(token=good)) is None
    for token in (bad, stranger, garbage):
        assert decide(authorizer, headers(token=token)) is not None
    fake.error = "request_error"
    assert decide(authorizer, headers(token=cold)) is not None
    assert caplog.records, "the refusals should have logged their reasons"
    for record in caplog.records:
        text = record.getMessage() + repr(record.args)
        for token in (good, bad, stranger, cold, garbage):
            assert token not in text


# --- Wiring: the ASGI app, the constant bodies, and configuration --------------------------


async def _asgi(app: Any, h: dict[bytes, list[bytes]], path: str = "/mcp", method: str = "POST"):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(name, value) for name, values in h.items() for value in values],
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("test", 1),
        "http_version": "1.1",
    }
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in messages[1:])
    return messages[0]["status"], body


def _wire(
    authorizer: AccessAuthorizer,
    h: dict[bytes, list[bytes]],
    path: str = "/mcp",
    method: str = "POST",
) -> tuple[int, bytes]:
    app = build_app(Gateway(toy_config(), **FAST_SUPERVISOR), authorize=authorizer)
    return run(_asgi(app, h, path=path, method=method))


def test_refusals_have_constant_bodies_whatever_the_reason(private_keys, verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    status_no_token, body_no_token = _wire(authorizer, headers())
    bad = sign(private_keys, claims={"iss": "https://evil.example.org"})
    status_bad, body_bad = _wire(authorizer, headers(token=bad))
    assert (status_no_token, body_no_token) == (401, b'{"error": "unauthorized"}')
    assert (status_bad, body_bad) == (401, b'{"error": "unauthorized"}')


def test_wire_403_and_503_bodies(private_keys, fake, verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    stranger = sign(private_keys, claims={"email": "stranger@example.org"})
    assert _wire(authorizer, headers(token=stranger))[0] == 403
    fake.error = "request_error"
    fresh = make_verifier(fake)
    status, body = _wire(
        AccessAuthorizer(fresh, (ALLOWED_EMAIL,)), headers(token=sign(private_keys))
    )
    assert status == 503
    assert json.loads(body) == {"error": "unavailable"}


def test_health_stays_open_and_mcp_needs_a_jwt(verifier) -> None:
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    assert _wire(authorizer, headers(), path="/health", method="GET")[0] == 200
    assert _wire(authorizer, headers(), path="/mcp", method="GET")[0] == 401


def test_unconfigured_gateway_fails_closed_on_every_route(private_keys) -> None:
    token = sign(private_keys)
    app = build_app(Gateway(toy_config(), **FAST_SUPERVISOR))
    assert run(_asgi(app, headers(token=token)))[0] == 401


def _access_config(**overrides: Any) -> dict[str, Any]:
    server = {"host": "127.0.0.1", "port": 8765, "hostname": HOSTNAME}
    raw = gateway_config_dict(server=server)
    access: dict[str, Any] = {
        "team_domain": TEAM_DOMAIN,
        "audience": AUDIENCE,
        "policy_ids": [],
        "allowed_emails": [ALLOWED_EMAIL],
    }
    access.update(overrides)
    raw["access"] = access
    return raw


def test_complete_access_config_builds_the_production_hook(monkeypatch) -> None:
    def no_network(*_args: Any) -> None:  # pragma: no cover - failing here means a network call
        raise AssertionError("tests must not fetch the team JWKS")

    monkeypatch.setattr(access_mod, "fetch_team_jwks", no_network)
    config = parse_config(_access_config())
    require_access(config)
    server, _gateway = make_server(config)
    assert server is not None
    authorizer = build_access_authorizer(config)
    assert _wire(authorizer, headers())[0] == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"unknown_key": "x"},
        {"team_domain": "https://" + TEAM_DOMAIN},
        {"team_domain": ""},
        {"audience": "two words"},
        {"audience": ""},
        {"policy_ids": [""]},
        {"allowed_emails": ["not-an-email"]},
        {"allowed_emails": ["a@b@c"]},
        {"allowed_emails": ["owner @example.org"]},
    ],
)
def test_malformed_access_table_is_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_config(_access_config(**overrides))


@pytest.mark.parametrize("hostname", ["https://tools.example.org", "tools.example.org/mcp", "a b"])
def test_malformed_hostname_is_refused(hostname: str) -> None:
    raw = _access_config()
    raw["server"]["hostname"] = hostname
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_hostname_and_allowlist_are_normalized() -> None:
    raw = _access_config(allowed_emails=["Owner@Example.ORG"])
    raw["server"]["hostname"] = "Tools.Praxia.Systems"
    config = parse_config(raw)
    assert config.server.hostname == "tools.praxia.systems"
    assert config.access.allowed_emails == ("owner@example.org",)


def test_serve_refuses_without_access_table() -> None:
    config = toy_config()
    with pytest.raises(ConfigError):
        require_access(config)


def test_serve_refuses_without_hostname_or_allowlist() -> None:
    no_host = parse_config({**_access_config(), "server": {"host": "127.0.0.1", "port": 8765}})
    with pytest.raises(ConfigError):
        require_access(no_host)
    empty = parse_config(_access_config(allowed_emails=[]))
    with pytest.raises(ConfigError, match="nobody could sign in"):
        require_access(empty)


def test_identity_checks_run_before_the_allowlist(private_keys, verifier) -> None:
    # The allowlist is the last check (FR-2): a token failing a Task 2 rule gets 401, not 403.
    authorizer = AccessAuthorizer(verifier, (ALLOWED_EMAIL,))
    token = sign(private_keys, claims={"type": "service", "email": "stranger@example.org"})
    refusal = decide(authorizer, headers(token=token))
    assert refusal is not None and refusal.status == 401
    assert refusal.reason == "invalid_token_type"


def test_helpers_compose_to_the_verified_identity(private_keys) -> None:
    assert access_mod.parse_jws_header(sign(private_keys)) == "test-key-1"
    identity = access_mod.validate_claims(_spec(), _base_claims(), NOW)
    assert identity.subject == ALLOWED_EMAIL
