# SPDX-License-Identifier: BUSL-1.1
"""JWT/OIDC bearer auth backend (the ``JwtAuthBackend``).

Third production backend besides token/password: the API trusts an external
identity provider (Entra ID, Keycloak, ...) and validates the bearer JWT it
issued -- signature, issuer, audience, expiry -- then maps its claims onto the
boundary :class:`~procworks.auth.Principal`. The core stays untouched: fine-
grained BZR eligibility keeps living in the kernel, this is the coarse layer.

Two mutually exclusive verification paths (chosen by configuration, never by
the token -- that closes the classic algorithm-confusion attack where an
attacker re-signs an RS256 token as HS256 with the public key as secret):

* **RS256 via JWKS** (``PROCWORKS_JWT_JWKS_URL``): the OIDC-standard path.
  Keys are fetched lazily and cached (5 min; an unknown ``kid`` refreshes
  -- key rotation -- but at most once per
  :data:`JWKS_MIN_REFRESH_SECONDS`, see :meth:`JwtAuthBackend._key_for`).
  Needs the optional ``cryptography`` package (same lazy dependency policy
  as the licensing layer: absent -> clear startup error).
* **HS256 via shared secret** (``PROCWORKS_JWT_HS256_SECRET``): stdlib-only,
  for gateways/tests that mint tokens themselves. The secret is at least
  :data:`MIN_HS256_SECRET_BYTES` long, or the start stops.

Claims mapping (all configurable): ``sub`` -> subject, the roles claim
(default ``roles``, dotted paths like Keycloaks ``realm_access.roles``
supported) is filtered against the known ProcWorks roles -- the IdP assigns
the role *names* ``admin``/``modeler``/``operator``/``viewer``/
``integration`` --, the agent claim (default ``agent_id``) binds the caller to
a concrete agent (a bound principal can only act as itself), the scopes claim
(default ``scope``, space-separated or list) feeds the ``/v1`` integration
scopes. Unknown roles/scopes are ignored, never an error -- an IdP may carry
app-foreign roles.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from procworks.auth import (
    ALL_SCOPES,
    KNOWN_ROLES,
    AuthError,
    Principal,
    bearer_token,
)
from procworks.web_address import check_web_address, open_web_address

#: Variable holding the address of the provider's signing keys.
_JWKS_URL_ENV = "PROCWORKS_JWT_JWKS_URL"

#: Clock leeway for exp/nbf comparisons (seconds) -- absorbs small skews
#: between the IdP and this host without weakening expiry meaningfully.
LEEWAY_SECONDS = 60.0
#: JWKS cache lifetime; an unknown ``kid`` additionally forces a refresh
#: (bounded by :data:`JWKS_MIN_REFRESH_SECONDS`).
JWKS_TTL_SECONDS = 300.0
#: Shortest gap between two fetches made for key ids the cache does not know.
#: Whatever the requests name, the provider's key endpoint is asked for
#: unknown key ids at most once in this time. A key the provider rotated in
#: is therefore accepted at once in the ordinary case and after this gap at
#: the latest -- far below :data:`JWKS_TTL_SECONDS`, which is what a deployment
#: would wait without the forced refresh.
JWKS_MIN_REFRESH_SECONDS = 30.0
#: Gap after a fetch that failed (provider unreachable, unusable document)
#: before the next one is tried. As long as the provider's fetch timeout
#: (5 s), so that a provider that does not answer occupies one request at a
#: time, and short enough that the sign-in works again seconds after the
#: provider does. Meanwhile requests that need the keys are refused.
JWKS_RETRY_SECONDS = 5.0
#: Minimum length of the shared HS256 secret in bytes: as long as the hash
#: the signature is made with (the rule of the JWS algorithms for HS256). A
#: shorter one stops the start.
MIN_HS256_SECRET_BYTES = 32


def _b64url(segment: str) -> bytes:
    """Decode one base64url JWT segment (padding restored)."""

    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise AuthError("malformed token encoding") from exc


def _default_fetcher(url: str) -> dict[str, Any]:
    """Fetch and parse a JWKS document (5s timeout, boundary-only I/O).

    :param url: the address checked at the start (:func:`procworks.web_address.check_web_address`).
    :returns: the document.
    :raises ValueError: the answer is no JSON object.
    :raises OSError: no usable answer, a redirect that is not followed
        included; the sign-in then fails closed.
    """

    with open_web_address(url, timeout=5) as response:
        parsed = json.load(response)
    if not isinstance(parsed, dict):
        raise ValueError("JWKS document must be a JSON object")
    return parsed


class JwtAuthBackend:
    """Validate IdP-issued bearer JWTs and map their claims to a Principal.

    :param issuer: the ``iss`` every token must carry.
    :param audience: the value the ``aud`` claim must contain.
    :param jwks_url: address of the provider's signing keys (RS256 path),
        ``https`` or ``http``
        (:func:`procworks.web_address.check_web_address`).
    :param hs256_secret: shared secret (HS256 path), at least
        :data:`MIN_HS256_SECRET_BYTES` bytes in UTF-8.
    :param roles_claim: claim (dotted path allowed) that lists the roles.
    :param agent_claim: claim that binds the caller to an agent.
    :param scopes_claim: claim that lists the integration scopes.
    :param fetcher: replaces the HTTP fetch of the keys (tests).
    :param now: replaces the clock (tests); seconds since the epoch.
    :raises ValueError: when not exactly one of ``jwks_url`` and
        ``hs256_secret`` is given, when ``jwks_url`` is no web address, when
        the secret is too short (the message
        names the variable, the length found and the minimum, never the
        secret), or when the RS256 path lacks the ``cryptography`` package.
        The API builds the backend while it starts, so each of them stops
        the start.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str | None = None,
        hs256_secret: str | None = None,
        roles_claim: str = "roles",
        agent_claim: str = "agent_id",
        scopes_claim: str = "scope",
        fetcher: Callable[[str], dict[str, Any]] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        if bool(jwks_url) == bool(hs256_secret):
            raise ValueError(
                "configure exactly one of PROCWORKS_JWT_JWKS_URL (RS256) and "
                "PROCWORKS_JWT_HS256_SECRET (HS256) -- never both, never none"
            )
        if jwks_url is not None:
            # Fail at startup, not at the first request: the RS256 path needs
            # the optional cryptography package (lazy policy like licensing).
            check_web_address(
                _JWKS_URL_ENV,
                jwks_url,
                content="the signing keys of the identity provider",
            )
            self._import_crypto()
        secret = hs256_secret.encode("utf-8") if hs256_secret else None
        if secret is not None and len(secret) < MIN_HS256_SECRET_BYTES:
            # A security setting that is not sufficient stops the start; it
            # never runs in a weaker form. The length is named, the value not.
            raise ValueError(
                f"PROCWORKS_JWT_HS256_SECRET is too short: {len(secret)} bytes, "
                f"at least {MIN_HS256_SECRET_BYTES} are required (HS256 needs a "
                "secret as long as its hash). Generate one with "
                "'openssl rand -base64 48' and give the same value to the "
                "service that issues the tokens."
            )
        self._issuer = issuer
        self._audience = audience
        self._jwks_url = jwks_url
        self._secret = secret
        self._roles_claim = roles_claim
        self._agent_claim = agent_claim
        self._scopes_claim = scopes_claim
        self._fetcher = fetcher or _default_fetcher
        self._now = now or time.time
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        # One fetch at a time: requests that need a fetch wait here and then
        # use what the first one brought (see ``_key_for``).
        self._refresh_lock = threading.Lock()
        # When the last fetch for an unknown key id was started, and when the
        # last fetch failed -- ``None`` until it first happens.
        self._forced_at: float | None = None
        self._failed_at: float | None = None

    @classmethod
    def from_env(cls) -> JwtAuthBackend:
        """Build the backend from ``PROCWORKS_JWT_*`` (issuer/audience required)."""

        issuer = os.environ.get("PROCWORKS_JWT_ISSUER", "").strip()
        audience = os.environ.get("PROCWORKS_JWT_AUDIENCE", "").strip()
        if not issuer or not audience:
            raise ValueError(
                "PROCWORKS_AUTH=jwt requires PROCWORKS_JWT_ISSUER and "
                "PROCWORKS_JWT_AUDIENCE"
            )
        return cls(
            issuer=issuer,
            audience=audience,
            jwks_url=os.environ.get(_JWKS_URL_ENV, "").strip() or None,
            hs256_secret=os.environ.get("PROCWORKS_JWT_HS256_SECRET", "").strip()
            or None,
            roles_claim=os.environ.get("PROCWORKS_JWT_ROLES_CLAIM", "roles").strip(),
            agent_claim=os.environ.get("PROCWORKS_JWT_AGENT_CLAIM", "agent_id").strip(),
            scopes_claim=os.environ.get("PROCWORKS_JWT_SCOPES_CLAIM", "scope").strip(),
        )

    # -- AuthBackend protocol ----------------------------------------------

    def authenticate(self, authorization: str | None) -> Principal:
        token = bearer_token(authorization)
        if token is None:
            raise AuthError("missing bearer token")
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("malformed token")
        header_b64, payload_b64, signature_b64 = parts
        try:
            header = json.loads(_b64url(header_b64))
            payload = json.loads(_b64url(payload_b64))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AuthError("malformed token payload") from exc
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise AuthError("malformed token payload")
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        signature = _b64url(signature_b64)
        self._verify_signature(header, signing_input, signature)
        self._verify_claims(payload)
        return self._principal_from(payload)

    # -- signature ----------------------------------------------------------

    def _verify_signature(
        self, header: dict[str, Any], signing_input: bytes, signature: bytes
    ) -> None:
        """Verify per the *configured* path; the token never picks the alg.

        A token whose header carries ``crit`` is refused whatever it holds: the
        field lists extensions a receiver has to understand or reject the token
        (RFC 7515, 4.1.11), and ProcWorks understands none. An empty list,
        another type or the name of a standard field is not allowed there
        either. Checked before a key is looked up. Every other header field that
        is not known here is ignored, as the standard wants it.

        :param header: the decoded token header.
        :param signing_input: the signed text, ``header.payload`` as received.
        :param signature: the decoded signature.
        :raises AuthError: extension demanded, another algorithm than the
            configured one, no usable key, or the signature does not fit.
        """

        if "crit" in header:
            raise AuthError("token header demands an unsupported extension")
        alg = header.get("alg")
        if self._secret is not None:
            if alg != "HS256":
                raise AuthError("token algorithm must be HS256")
            expected = hmac.new(self._secret, signing_input, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, signature):
                raise AuthError("invalid token signature")
            return
        if alg != "RS256":
            raise AuthError("token algorithm must be RS256")
        key = self._key_for(header.get("kid"))
        padding, hashes = self._import_crypto()
        try:
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except Exception as exc:  # noqa: BLE001 -- any crypto failure is a 401
            raise AuthError("invalid token signature") from exc

    @staticmethod
    def _import_crypto() -> tuple[Any, Any]:
        """Lazy cryptography import with a clear error when it is missing."""

        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding
        except ImportError as exc:  # pragma: no cover - env-dependent
            raise ValueError(
                "the RS256/JWKS path needs the optional 'cryptography' package "
                "(pip install 'procworks[jwt]')"
            ) from exc
        return padding, hashes

    def _key_for(self, kid: object) -> Any:
        """Resolve the verification key for ``kid`` from the cached JWKS.

        The provider's key endpoint is asked sparingly, whatever the tokens
        name:

        * A key the fresh cache knows is returned at once -- without a fetch
          and without waiting for one that is under way.
        * An **expired cache** (older than :data:`JWKS_TTL_SECONDS`, or never
          filled) is refreshed before any key is used. Nothing is trusted
          past its lifetime: if that fetch fails, the request is refused (401,
          fail **closed** -- auth never degrades to unauthenticated), and no
          new fetch is tried for :data:`JWKS_RETRY_SECONDS`; requests in that
          gap are refused without one.
        * A **key id the fresh cache does not know** forces a refresh (key
          rotation), but at most one per :data:`JWKS_MIN_REFRESH_SECONDS`.
          Within that gap an unknown key id is refused without a fetch. The
          gap only holds back fetches for unknown key ids -- the refresh of an
          expired cache is never delayed by it.
        * Requests that arrive together share one fetch: the others wait for
          it and use its result.

        :param kid: the ``kid`` of the token header; anything but a string
            counts as "names no key id".
        :returns: the public key to verify the signature with.
        :raises AuthError: unknown key id, no key id although the provider
            publishes several keys, or the keys could not be fetched.
        """

        wanted = kid if isinstance(kid, str) else None
        if not self._expired(self._now()) and (wanted is None or wanted in self._keys):
            return self._cached_key(wanted)
        with self._refresh_lock:
            # Decide again under the lock: a request that waited for another
            # one's fetch finds its result here and does not fetch again.
            now = self._now()
            if self._expired(now):
                if self._within(self._failed_at, now, JWKS_RETRY_SECONDS):
                    raise AuthError("could not fetch the token signing keys")
                self._refresh_keys()
            elif (
                wanted is not None
                and wanted not in self._keys
                and not self._within(self._forced_at, now, JWKS_MIN_REFRESH_SECONDS)
            ):
                # Noted before the fetch, so the gap also follows one that fails.
                self._forced_at = now
                self._refresh_keys()
        return self._cached_key(wanted)

    def _expired(self, now: float) -> bool:
        """Whether the cached keys are past :data:`JWKS_TTL_SECONDS` (or absent)."""

        return now - self._fetched_at > JWKS_TTL_SECONDS

    @staticmethod
    def _within(since: float | None, now: float, seconds: float) -> bool:
        """Whether fewer than ``seconds`` have passed since ``since``.

        :param since: the moment the gap started, ``None`` if it never did.
        :param now: the current time of the backend's clock.
        :param seconds: length of the gap.
        :returns: ``True`` only for ``0 <= now - since < seconds``. A clock
            that was set back (negative difference) ends the gap, so a gap
            never lasts longer than its length.
        """

        return since is not None and 0 <= now - since < seconds

    def _cached_key(self, wanted: str | None) -> Any:
        """Pick the key for ``wanted`` from the cache as it is, without a fetch.

        :param wanted: the key id of the token, ``None`` if it names none.
        :returns: the key of that id; for a token without key id the only
            key of a single-key JWKS.
        :raises AuthError: the id is not in the cache, or the token names no
            key id while the cache holds none or several keys.
        """

        keys = self._keys  # one snapshot: a refresh replaces the whole dict
        if wanted is not None:
            key = keys.get(wanted)
            if key is None:
                raise AuthError("unknown token key id")
            return key
        if len(keys) == 1:  # kid-less token against a single-key JWKS
            return next(iter(keys.values()))
        raise AuthError("token names no key id")

    def _refresh_keys(self) -> None:
        """Replace the cached keys with the provider's current ones.

        Called only under ``_refresh_lock``. On success the cache holds the
        new keys and its lifetime starts again. On any failure the cache
        stays as it was, the moment is noted for
        :data:`JWKS_RETRY_SECONDS`, and the error is passed on.

        :raises AuthError: the fetch failed or the document holds no usable
            RSA key.
        """

        try:
            keys = self._fetch_keys()
        except AuthError:
            self._failed_at = self._now()
            raise
        self._keys = keys
        self._fetched_at = self._now()

    def _fetch_keys(self) -> dict[str, Any]:
        """Fetch the JWKS and turn its RSA signing keys into public keys.

        :returns: key id -> public key; keys of another type or use and
            entries that cannot be read are left out.
        :raises AuthError: the fetch failed (any error of the fetcher), or no
            usable RSA key is left.
        """

        from cryptography.hazmat.primitives.asymmetric import rsa

        assert self._jwks_url is not None
        try:
            document = self._fetcher(self._jwks_url)
        except Exception as exc:  # noqa: BLE001 -- fail closed on fetch errors
            raise AuthError("could not fetch the token signing keys") from exc
        keys: dict[str, Any] = {}
        for jwk in document.get("keys", []):
            if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
                continue
            if jwk.get("use") not in (None, "sig"):
                continue
            try:
                modulus = int.from_bytes(_b64url(str(jwk["n"])), "big")
                exponent = int.from_bytes(_b64url(str(jwk["e"])), "big")
            except (KeyError, AuthError):
                continue
            public = rsa.RSAPublicNumbers(exponent, modulus).public_key()
            keys[str(jwk.get("kid", ""))] = public
        if not keys:
            raise AuthError("the JWKS document contains no usable RSA key")
        return keys

    # -- claims --------------------------------------------------------------

    def _verify_claims(self, payload: dict[str, Any]) -> None:
        now = self._now()
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            raise AuthError("token has no expiry")
        if now > float(exp) + LEEWAY_SECONDS:
            raise AuthError("token expired")
        nbf = payload.get("nbf")
        if isinstance(nbf, (int, float)) and now < float(nbf) - LEEWAY_SECONDS:
            raise AuthError("token not yet valid")
        if payload.get("iss") != self._issuer:
            raise AuthError("wrong token issuer")
        if self._audience not in self._audiences(payload.get("aud")):
            raise AuthError("wrong token audience")

    @staticmethod
    def _audiences(aud: object) -> list[object]:
        """Normalise the ``aud`` claim to a list (RFC 7519 §4.1.3).

        The claim is either a single string or an array of strings; anything
        else (missing, number, object) yields an empty list, so the audience
        check in :meth:`_verify_claims` fails closed.
        """

        if isinstance(aud, str):
            return [aud]
        if isinstance(aud, list):
            return aud
        return []

    def _principal_from(self, payload: dict[str, Any]) -> Principal:
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise AuthError("token has no subject")
        # Unknown roles/scopes are dropped, never an error (see module doc).
        roles = KNOWN_ROLES & set(self._string_list(self._claim(payload, self._roles_claim)))
        scopes = ALL_SCOPES & set(self._string_list(self._claim(payload, self._scopes_claim)))
        agent = payload.get(self._agent_claim)
        display = payload.get("name") or payload.get("preferred_username")
        return Principal(
            subject=subject,
            agent_id=agent if isinstance(agent, str) and agent else None,
            roles=roles,
            scopes=scopes,
            display_name=display if isinstance(display, str) else None,
        )

    @staticmethod
    def _claim(payload: dict[str, Any], path: str) -> object:
        """Resolve a possibly dotted claim path (Keycloak: realm_access.roles)."""

        current: object = payload
        for part in path.split("."):
            if not isinstance(current, dict):
                return None
            current = current.get(part)
        return current

    @staticmethod
    def _string_list(value: object) -> list[str]:
        """Normalise a claim to a string list (list, or space-separated str)."""

        if isinstance(value, str):
            return value.split()
        if isinstance(value, list):
            return [str(v) for v in value]
        return []
