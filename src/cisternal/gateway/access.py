"""Cloudflare Access JWT verification for the gateway, at parity with praxia-mcp-remote (FR-2).

Reference: ``praxia/crates/praxia-mcp-remote/src/auth/access.rs`` (``verify_headers_at``,
``validate_claims``) and ``cache.rs``. Every refusal carries the reference's reason name where the reference has one. Some reason strings differ from the
reference, and the differences are stricter checks or diagnostic only (exp and nbf reason strings,
``isspace`` for whitespace, base64 alphabet and padding). The reason goes to the debug log only;
the HTTP body is a constant per status, so a client never sees which check failed.

Order of checks, as in the reference:

1. exactly one ``Host`` header, equal to the configured hostname (case-insensitive);
2. exactly one ``Cf-Access-Jwt-Assertion`` header, not empty;
3. the JWS header: parseable, ``alg`` RS256 only, a non-empty ``kid``; ``jku``/``jwk``/``x5u``
   are ignored;
4. the signing key from the JWKS cache (503 when the cache is cold or stale and the fetch fails;
   401 ``unknown_kid`` when the key is absent);
5. the signature, and the required claims with ``iss`` and ``aud`` matching;
6. the explicit time, lifetime and identity rules (``validate_claims``);
7. the allowlist (403 for a valid JWT whose email is not listed).

The token and every header value that carries it are never logged.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

from joserfc import jwt
from joserfc.jwk import RSAKey

from cisternal.gateway.config import AccessSpec, GatewayConfig

logger = logging.getLogger(__name__)

CF_ACCESS_JWT_HEADER = b"cf-access-jwt-assertion"
HOST_HEADER = b"host"
# The key under scope["state"] where the verified VerifiedIdentity is stored for the audit log.
IDENTITY_STATE_KEY = "cisternal_identity"

CLOCK_SKEW_SECS = 60
# Limit on the time left on a person token (exp - now). Cloudflare Access Managed OAuth keeps iat at
# the first sign-in and gives each refreshed token a fresh exp about 900 s ahead, so iat age and
# exp - iat say nothing about the token's remaining life. Revised 2026-12-23: the old lifetime and
# iat-age limits refused every refreshed token 30 minutes after sign-in.
PERSON_MAX_REMAINING_SECS = 3600

JWKS_MAX_CACHE_AGE_SECS = 3600.0
JWKS_REFETCH_COOLDOWN_SECS = 60.0
# urllib has one timeout; access.rs splits 5 s connect and 10 s total.
JWKS_FETCH_TIMEOUT_SECS = 10.0
JWKS_MAX_BYTES = 256 * 1024

ACCESS_ALG = "RS256"
# The algorithm names the reference's ``jsonwebtoken`` 9.3.1 can parse. Any other ``alg`` string
# fails header parsing there (``malformed_jwt_header``), not ``unsupported_alg``.
_PARSEABLE_ALGS = frozenset(
    {
        "HS256",
        "HS384",
        "HS512",
        "ES256",
        "ES384",
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "EdDSA",
    }
)
_REQUIRED_CLAIMS = ("exp", "nbf", "iat", "iss", "aud", "sub")
_OPTIONAL_STRING_CLAIMS = ("email", "common_name", "type", "policy_id")


class AccessRefused(Exception):
    """A request failed a Task 2 check. ``reason`` is the reference's reason string (401)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class KeyServerUnavailable(Exception):
    """The JWKS cache is cold or older than an hour and the fetch failed (503)."""


class JwksFetchError(Exception):
    """A JWKS fetch failed. ``reason`` is one of the reference's fetch reasons."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class VerifiedIdentity:
    """A verified person JWT. ``subject`` is the lower-cased email, with no plus folding."""

    kind: str
    subject: str
    jwt_sub: str


@dataclass(frozen=True)
class Refusal:
    """An HTTP refusal for the ASGI layer. ``reason`` is for the debug log only."""

    status: int
    error: str
    reason: str


UNAUTHORIZED = Refusal(401, "unauthorized", "unauthorized")
FORBIDDEN = Refusal(403, "forbidden", "email_not_allowed")
UNAVAILABLE = Refusal(503, "unavailable", "key_server_unavailable")
UNCONFIGURED = Refusal(401, "unauthorized", "unconfigured")

FetchKeys = Callable[[], dict[str, RSAKey]]


def _is_visible(raw: bytes) -> bool:
    return all(0x20 <= byte < 0x7F or byte == 0x09 for byte in raw)


def _single_header(headers: Mapping[bytes, list[bytes]], name: bytes) -> str | None:
    """The one value of ``name`` as text, or None when absent, duplicated or not visible ASCII."""
    values = headers.get(name, [])
    if len(values) != 1 or not _is_visible(values[0]):
        return None
    return values[0].decode("ascii")


def _b64url_json_object(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    try:
        raw = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
        value = json.loads(raw)
    except (binascii.Error, ValueError):
        raise AccessRefused("malformed_jwt_header") from None
    except RecursionError:
        # json.loads recurses on nested arrays and objects; a deep header must be a refusal, not
        # an uncaught 500.
        raise AccessRefused("malformed_jwt_header") from None
    if not isinstance(value, dict):
        raise AccessRefused("malformed_jwt_header")
    return value


def parse_jws_header(token: str) -> str:
    """Return the trimmed ``kid`` after the reference's header checks. Raises ``AccessRefused``."""
    parts = token.split(".")
    if len(parts) != 3:
        raise AccessRefused("malformed_jwt_header")
    header = _b64url_json_object(parts[0])
    alg = header.get("alg")
    kid = header.get("kid")
    if not isinstance(alg, str) or alg not in _PARSEABLE_ALGS:
        raise AccessRefused("malformed_jwt_header")
    if kid is not None and not isinstance(kid, str):
        raise AccessRefused("malformed_jwt_header")
    if alg != ACCESS_ALG:
        raise AccessRefused("unsupported_alg")
    trimmed = (kid or "").strip()
    if not trimmed:
        raise AccessRefused("missing_kid")
    return trimmed


def _is_int(value: Any) -> bool:
    return type(value) is int  # bool is a subclass of int and must not pass


def verify_signature_and_claims(
    token: str, key: RSAKey, issuer: str, audience: str
) -> dict[str, Any]:
    """Check the RS256 signature, the required claims, and ``iss``/``aud``.

    Every failure is ``invalid_signature_or_claims``, as in the reference, whose ``jsonwebtoken``
    rejects these before ``validate_claims`` runs. The time bounds are not checked here: they are
    ``validate_claims`` reasons, so each one stays reachable.
    """
    try:
        decoded = jwt.decode(token, key, algorithms=[ACCESS_ALG])
    except Exception:  # joserfc raises several types; none may reach the log with the token
        raise AccessRefused("invalid_signature_or_claims") from None
    claims = decoded.claims
    if not isinstance(claims, dict):
        raise AccessRefused("invalid_signature_or_claims")
    for name in _REQUIRED_CLAIMS:
        if claims.get(name) is None:
            raise AccessRefused("invalid_signature_or_claims")
    if not all(_is_int(claims[name]) for name in ("exp", "nbf", "iat")):
        raise AccessRefused("invalid_signature_or_claims")
    if not isinstance(claims["iss"], str) or not isinstance(claims["sub"], str):
        raise AccessRefused("invalid_signature_or_claims")
    for name in _OPTIONAL_STRING_CLAIMS:
        value = claims.get(name)
        if value is not None and not isinstance(value, str):
            raise AccessRefused("invalid_signature_or_claims")
    if claims["iss"] != issuer:
        raise AccessRefused("invalid_signature_or_claims")
    aud = claims["aud"]
    audiences = [aud] if isinstance(aud, str) else aud
    if not isinstance(audiences, list) or not all(isinstance(a, str) for a in audiences):
        raise AccessRefused("invalid_signature_or_claims")
    if audience not in audiences:
        raise AccessRefused("invalid_signature_or_claims")
    return claims


def validate_claims(spec: AccessSpec, claims: Mapping[str, Any], now: int) -> VerifiedIdentity:
    """The explicit time, lifetime and identity rules (``validate_claims`` in access.rs)."""
    exp, nbf, iat = claims["exp"], claims["nbf"], claims["iat"]
    if exp < now - CLOCK_SKEW_SECS:
        raise AccessRefused("expired")
    if nbf > now + CLOCK_SKEW_SECS:
        raise AccessRefused("not_before_future")
    if iat > now + CLOCK_SKEW_SECS:
        raise AccessRefused("iat_future")
    if exp < iat or exp - now > PERSON_MAX_REMAINING_SECS + CLOCK_SKEW_SECS:
        raise AccessRefused("lifetime_exceeded")

    email = claims.get("email")
    common_name = claims.get("common_name")
    if email is not None and common_name is not None:
        raise AccessRefused("both_identity_claims")
    if email is None and common_name is None:
        raise AccessRefused("missing_identity_claim")
    if email is None:
        # A service token. Its path is not enabled (D12).
        raise AccessRefused("service_token_not_enabled")
    if claims.get("type") != "app":
        raise AccessRefused("invalid_token_type")
    if email == "" or any(char.isspace() for char in email):
        raise AccessRefused("invalid_email")
    if spec.policy_ids:
        policy_id = claims.get("policy_id")
        if policy_id is None or policy_id not in spec.policy_ids:
            raise AccessRefused("policy_id_mismatch")
    jwt_sub = claims["sub"].strip()
    if not jwt_sub:
        raise AccessRefused("missing_sub")
    return VerifiedIdentity(kind="email", subject=email.lower(), jwt_sub=jwt_sub)


class JwksCache:
    """Team JWKS keys with the reference's 1 h maximum age and 60 s refetch cooldown.

    Fetches run in a worker thread and are serialized by a lock, so a burst of unknown kids
    causes at most one fetch per cooldown.
    """

    def __init__(self, fetch: FetchKeys, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, RSAKey] = {}
        self._last_success: float | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()

    def _cooling(self, now: float) -> bool:
        return self._last_attempt is not None and now - self._last_attempt < (
            JWKS_REFETCH_COOLDOWN_SECS
        )

    def _cached_answer(self, kid: str, now: float) -> tuple[bool, RSAKey | None]:
        """(True, answer) when the cache decides without fetching, else (False, None)."""
        if self._last_success is None or now - self._last_success > JWKS_MAX_CACHE_AGE_SECS:
            return False, None
        if kid in self._keys:
            return True, self._keys[kid]
        if self._cooling(now):
            return True, None
        return False, None

    async def key_for_kid(self, kid: str) -> RSAKey | None:
        decided, answer = self._cached_answer(kid, self._clock())
        if decided:
            return answer

        async with self._lock:
            now = self._clock()
            decided, answer = self._cached_answer(kid, now)
            if decided:
                return answer
            if self._cooling(now) and (
                self._last_success is None or now - self._last_success > JWKS_MAX_CACHE_AGE_SECS
            ):
                raise KeyServerUnavailable

            reason = "fetch_error"
            try:
                fetched: dict[str, RSAKey] | None = await asyncio.to_thread(self._fetch)
            except JwksFetchError as exc:
                fetched, reason = None, exc.reason
            except Exception:
                fetched, reason = None, "fetch_error"
            finished = self._clock()
            self._last_attempt = finished
            if fetched is not None:
                self._keys = fetched
                self._last_success = finished
                return self._keys.get(kid)

            logger.warning("failed to fetch Cloudflare Access JWKS: %s", reason)
            if self._last_success is None or finished - self._last_success > (
                JWKS_MAX_CACHE_AGE_SECS
            ):
                raise KeyServerUnavailable
            return self._keys.get(kid)


def parse_jwks(document: Any) -> dict[str, RSAKey]:
    """RSA keys keyed by trimmed ``kid``. Keeps only RSA keys with no ``alg`` other than RS256."""
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise JwksFetchError("invalid_jwks_json")
    keys: dict[str, RSAKey] = {}
    for entry in document["keys"]:
        if not isinstance(entry, dict) or entry.get("kty") != "RSA":
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            continue
        alg = entry.get("alg")
        if alg is not None and alg != ACCESS_ALG:
            continue
        try:
            keys[kid.strip()] = RSAKey.import_key(entry)
        except Exception:
            continue
    if not keys:
        raise JwksFetchError("empty_rsa_jwks")
    return keys


def jwks_url(spec: AccessSpec) -> str:
    return f"https://{spec.team_domain}/cdn-cgi/access/certs"


def fetch_team_jwks(url: str) -> dict[str, RSAKey]:
    """Production fetch of the team JWKS. Blocking; called from a worker thread."""
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=JWKS_FETCH_TIMEOUT_SECS) as response:
            if response.status != 200:
                raise JwksFetchError("non_success_status")
            body = response.read(JWKS_MAX_BYTES + 1)
    except urllib.error.HTTPError:
        raise JwksFetchError("non_success_status") from None
    except (urllib.error.URLError, OSError):
        raise JwksFetchError("request_error") from None
    if len(body) > JWKS_MAX_BYTES:
        raise JwksFetchError("invalid_jwks_json")
    try:
        document = json.loads(body)
    except ValueError:
        raise JwksFetchError("invalid_jwks_json") from None
    return parse_jwks(document)


def _scope_headers(scope: Mapping[str, Any]) -> dict[bytes, list[bytes]]:
    headers: dict[bytes, list[bytes]] = {}
    for name, value in scope.get("headers", []):
        headers.setdefault(bytes(name).lower(), []).append(bytes(value))
    return headers


class AccessVerifier:
    """Verifies the Host and the Access JWT. ``fetch`` and both clocks can be injected."""

    def __init__(
        self,
        spec: AccessSpec,
        hostname: str,
        *,
        fetch: FetchKeys,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
    ) -> None:
        if spec.team_domain is None or spec.audience is None:
            raise ValueError("AccessVerifier needs team_domain and audience")
        self._spec = spec
        self._hostname = hostname
        self._issuer = f"https://{spec.team_domain}"
        self._audience = spec.audience
        self._cache = JwksCache(fetch, clock=clock)
        self._now = now

    async def verify_headers(self, headers: Mapping[bytes, list[bytes]]) -> VerifiedIdentity:
        return await self.verify_headers_at(headers, int(self._now()))

    async def verify_headers_at(
        self, headers: Mapping[bytes, list[bytes]], now: int
    ) -> VerifiedIdentity:
        host = _single_header(headers, HOST_HEADER)
        if host is None:
            raise AccessRefused("missing_or_duplicate_host")
        if host.lower() != self._hostname.lower():
            raise AccessRefused("host_mismatch")

        token = _single_header(headers, CF_ACCESS_JWT_HEADER)
        if token is None:
            raise AccessRefused("missing_or_duplicate_jwt")
        if token == "":
            raise AccessRefused("empty_jwt")

        kid = parse_jws_header(token)
        key = await self._cache.key_for_kid(kid)
        if key is None:
            raise AccessRefused("unknown_kid")

        claims = verify_signature_and_claims(token, key, self._issuer, self._audience)
        return validate_claims(self._spec, claims, now)


class AccessAuthorizer:
    """The FR-2 hook: a ``Refusal`` for every failed check, ``None`` for an allowed request."""

    def __init__(self, verifier: AccessVerifier, allowed_emails: tuple[str, ...]) -> None:
        self._verifier = verifier
        self._allowed = frozenset(allowed_emails)

    async def __call__(self, scope: MutableMapping[str, Any]) -> Refusal | None:
        headers = _scope_headers(scope)
        try:
            identity = await self._verifier.verify_headers(headers)
        except AccessRefused as exc:
            logger.debug("Access JWT refused: %s", exc.reason)
            return Refusal(UNAUTHORIZED.status, UNAUTHORIZED.error, exc.reason)
        except KeyServerUnavailable:
            return UNAVAILABLE
        # Hand the verified identity to the audit layer: the ASGI wrapper (refusals) and the tool
        # middleware (calls) read it from the scope's state. Nothing else from the request is kept.
        scope.setdefault("state", {})[IDENTITY_STATE_KEY] = identity
        if identity.subject not in self._allowed:
            logger.debug("Access JWT valid but email not on the allowlist")
            return FORBIDDEN
        return None


def build_access_authorizer(config: GatewayConfig) -> AccessAuthorizer:
    """The production hook for a config whose ``[access]`` table passed ``require_access``."""
    spec = config.access
    if spec.team_domain is None or config.server.hostname is None:
        raise ValueError("build_access_authorizer needs a validated [access] table")
    url = jwks_url(spec)
    verifier = AccessVerifier(
        spec,
        config.server.hostname,
        fetch=lambda: fetch_team_jwks(url),
    )
    return AccessAuthorizer(verifier, spec.allowed_emails)
