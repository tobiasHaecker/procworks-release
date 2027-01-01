# SPDX-License-Identifier: BUSL-1.1
"""JWT backend: the signing keys are fetched sparingly, the shared secret is long.

Two promises of :class:`procworks.auth_jwt.JwtAuthBackend`:

* **Key ids the cache does not know cause at most one fetch per interval.**
  However many requests name unknown key ids, the provider's key endpoint is
  asked once per :data:`~procworks.auth_jwt.JWKS_MIN_REFRESH_SECONDS`; a
  failed fetch is not repeated before
  :data:`~procworks.auth_jwt.JWKS_RETRY_SECONDS` have passed; requests that
  arrive together share one fetch. A key the provider really rotated in is
  still accepted at once when nothing else asked for unknown keys, and after
  the interval at the latest otherwise. Keys the cache knows never wait.
* **The shared HS256 secret is at least 32 bytes long**, or the start stops
  with a message that names the variable, the length found and the minimum
  -- never the secret.

The RS256 tests need the optional ``cryptography`` package and skip without
it, like the other JWKS tests.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from procworks import create_auth_backend
from procworks.auth import AuthError
from procworks.auth_jwt import (
    JWKS_MIN_REFRESH_SECONDS,
    JWKS_RETRY_SECONDS,
    JWKS_TTL_SECONDS,
    MIN_HS256_SECRET_BYTES,
    JwtAuthBackend,
)

NOW = 1_754_700_000.0
ISS = "https://idp.example.org/realm"
AUD = "procworks"
_UNKNOWN = "unknown token key id"
_NO_KEYS = "could not fetch the token signing keys"


def _b64(data: bytes) -> str:
    """base64url without padding, as a JWT segment."""

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _claims(**overrides: Any) -> dict[str, Any]:
    """Valid claims for ``anna``; the expiry lies beyond every clock step here."""

    base: dict[str, Any] = {
        "iss": ISS,
        "aud": AUD,
        "exp": NOW + 7200,
        "sub": "anna",
        "roles": ["operator"],
    }
    base.update(overrides)
    return base


class _Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Provider:
    """Stand-in for the identity provider's key endpoint.

    Counts every fetch, can be switched to fail (``down``) and can hold a
    fetch until the test lets it go (``hold`` / ``entered`` / ``release``),
    so a test can look at the backend while a fetch is under way.
    """

    def __init__(self, *jwks: dict[str, Any]) -> None:
        self.keys = list(jwks)
        self.fetches = 0
        self.down = False
        self.hold = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self._count = threading.Lock()

    def __call__(self, _url: str) -> dict[str, Any]:
        with self._count:
            self.fetches += 1
        if self.hold:
            self.entered.set()
            assert self.release.wait(timeout=10), "the test never released the fetch"
        if self.down:
            raise OSError("provider unreachable")
        return {"keys": list(self.keys)}


@pytest.fixture(scope="module")
def signing_keys() -> dict[str, Any]:
    """Two RSA key pairs (``k1`` in use, ``k2`` rotated in later) with their JWKs."""

    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric import rsa

    def be(number: int) -> str:
        return _b64(number.to_bytes((number.bit_length() + 7) // 8, "big"))

    made: dict[str, Any] = {}
    for kid in ("k1", "k2"):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = key.public_key().public_numbers()
        made[kid] = key
        made[f"{kid}.jwk"] = {
            "kty": "RSA", "kid": kid, "use": "sig", "n": be(numbers.n), "e": be(numbers.e),
        }
    return made


def _rs256(key: Any, kid: str, **claims: Any) -> str:
    """A bearer header with an RS256 token signed by ``key`` under ``kid``."""

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": kid}).encode())
    body = _b64(json.dumps(_claims(**claims)).encode())
    signature = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"Bearer {head}.{body}.{_b64(signature)}"


def _backend(provider: _Provider, clock: _Clock) -> JwtAuthBackend:
    return JwtAuthBackend(
        issuer=ISS, audience=AUD, jwks_url="https://idp/jwks", fetcher=provider, now=clock
    )


def _warm(signing_keys: dict[str, Any]) -> tuple[JwtAuthBackend, _Provider, _Clock]:
    """A backend whose cache already holds ``k1`` (one fetch made)."""

    provider = _Provider(signing_keys["k1.jwk"])
    clock = _Clock()
    backend = _backend(provider, clock)
    assert backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject == "anna"
    assert provider.fetches == 1
    return backend, provider, clock


# --- unknown key ids: one fetch per interval --------------------------------


def test_many_unknown_key_ids_cause_one_fetch_within_the_interval(
    signing_keys: dict[str, Any],
) -> None:
    backend, provider, _clock = _warm(signing_keys)

    for number in range(50):
        with pytest.raises(AuthError, match=_UNKNOWN):
            backend.authenticate(_rs256(signing_keys["k1"], f"anders-{number}"))

    assert provider.fetches == 2  # the first asked the provider, the others did not


def test_after_the_interval_an_unknown_key_id_asks_once_more(
    signing_keys: dict[str, Any],
) -> None:
    backend, provider, clock = _warm(signing_keys)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    assert provider.fetches == 2

    clock.advance(JWKS_MIN_REFRESH_SECONDS - 1)  # still inside the interval
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    assert provider.fetches == 2

    clock.advance(1)  # the interval is over: exactly one further fetch
    for number in range(10):
        with pytest.raises(AuthError, match=_UNKNOWN):
            backend.authenticate(_rs256(signing_keys["k1"], f"anders-{number}"))
    assert provider.fetches == 3


def test_known_keys_keep_working_while_unknown_ones_are_held_back(
    signing_keys: dict[str, Any],
) -> None:
    backend, provider, _clock = _warm(signing_keys)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))

    for _ in range(5):
        assert backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject == "anna"
    assert provider.fetches == 2


# --- key rotation is still noticed -------------------------------------------


def test_a_rotated_key_is_accepted_at_once_when_nothing_asked_for_unknown_keys(
    signing_keys: dict[str, Any],
) -> None:
    """The ordinary rotation: the cache is fresh, the provider adds a key."""

    backend, provider, clock = _warm(signing_keys)
    clock.advance(10)
    provider.keys = [signing_keys["k1.jwk"], signing_keys["k2.jwk"]]

    assert backend.authenticate(_rs256(signing_keys["k2"], "k2")).subject == "anna"
    assert provider.fetches == 2
    # Both keys are known now; neither asks again.
    backend.authenticate(_rs256(signing_keys["k1"], "k1"))
    backend.authenticate(_rs256(signing_keys["k2"], "k2"))
    assert provider.fetches == 2


def test_a_rotated_key_is_accepted_after_the_interval_at_the_latest(
    signing_keys: dict[str, Any],
) -> None:
    """Held back by earlier unknown key ids, the new key waits the interval --
    not the cache lifetime."""

    backend, provider, clock = _warm(signing_keys)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))  # starts the interval
    clock.advance(1)
    provider.keys = [signing_keys["k1.jwk"], signing_keys["k2.jwk"]]

    clock.advance(1)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k2"], "k2"))
    assert provider.fetches == 2

    clock.advance(JWKS_MIN_REFRESH_SECONDS - 2)
    assert JWKS_MIN_REFRESH_SECONDS < JWKS_TTL_SECONDS
    assert backend.authenticate(_rs256(signing_keys["k2"], "k2")).subject == "anna"
    assert provider.fetches == 3


def test_an_expired_cache_is_refreshed_even_while_unknown_key_ids_are_held_back(
    signing_keys: dict[str, Any],
) -> None:
    """The regular refresh has its own rule: holding back unknown key ids
    never keeps the known keys from being renewed."""

    backend, provider, clock = _warm(signing_keys)
    clock.advance(JWKS_TTL_SECONDS - 10)
    provider.down = True
    with pytest.raises(AuthError, match=_NO_KEYS):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))  # starts the interval
    assert provider.fetches == 2
    provider.down = False

    clock.advance(11)  # the cache has expired, the interval still runs
    assert 11 < JWKS_MIN_REFRESH_SECONDS
    assert backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject == "anna"
    assert provider.fetches == 3


# --- a fetch that fails ---------------------------------------------------------


def test_after_a_failed_fetch_nothing_is_fetched_until_the_retry_gap_is_over(
    signing_keys: dict[str, Any],
) -> None:
    """Without keys every request is refused (never accepted unchecked), and
    the provider is asked again only after the gap."""

    provider = _Provider(signing_keys["k1.jwk"])
    provider.down = True
    clock = _Clock()
    backend = _backend(provider, clock)

    for _ in range(20):
        with pytest.raises(AuthError, match=_NO_KEYS):
            backend.authenticate(_rs256(signing_keys["k1"], "k1"))
    assert provider.fetches == 1

    clock.advance(JWKS_RETRY_SECONDS)  # still down: one more try, then the gap again
    for _ in range(20):
        with pytest.raises(AuthError, match=_NO_KEYS):
            backend.authenticate(_rs256(signing_keys["k1"], "k1"))
    assert provider.fetches == 2

    provider.down = False
    clock.advance(JWKS_RETRY_SECONDS)
    assert backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject == "anna"
    assert provider.fetches == 3


def test_a_failed_fetch_for_an_unknown_key_id_keeps_the_known_keys(
    signing_keys: dict[str, Any],
) -> None:
    backend, provider, _clock = _warm(signing_keys)
    provider.down = True

    with pytest.raises(AuthError, match=_NO_KEYS):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    with pytest.raises(AuthError, match=_UNKNOWN):  # held back, not fetched again
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    assert provider.fetches == 2
    assert backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject == "anna"
    assert provider.fetches == 2


def test_a_key_document_without_a_usable_key_counts_as_a_failed_fetch(
    signing_keys: dict[str, Any],
) -> None:
    provider = _Provider()  # answers, but with no key at all
    clock = _Clock()
    backend = _backend(provider, clock)

    with pytest.raises(AuthError, match="no usable RSA key"):
        backend.authenticate(_rs256(signing_keys["k1"], "k1"))
    with pytest.raises(AuthError, match=_NO_KEYS):
        backend.authenticate(_rs256(signing_keys["k1"], "k1"))
    assert provider.fetches == 1


def test_a_clock_set_back_never_holds_fetches_back_for_longer(
    signing_keys: dict[str, Any],
) -> None:
    """Both gaps count time that has passed; a clock that jumps back opens them."""

    backend, provider, clock = _warm(signing_keys)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    assert provider.fetches == 2

    clock.advance(-3600)
    with pytest.raises(AuthError, match=_UNKNOWN):
        backend.authenticate(_rs256(signing_keys["k1"], "anders"))
    assert provider.fetches == 3


# --- requests that arrive together ---------------------------------------------


def _in_threads(count: int, call: Callable[[int], None]) -> list[threading.Thread]:
    """Run ``call(index)`` in ``count`` threads; return the started threads."""

    threads = [threading.Thread(target=call, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    return threads


def test_requests_arriving_together_with_unknown_key_ids_share_one_fetch(
    signing_keys: dict[str, Any],
) -> None:
    backend, provider, _clock = _warm(signing_keys)
    provider.hold = True
    refused: list[str] = []

    def ask(index: int) -> None:
        try:
            backend.authenticate(_rs256(signing_keys["k1"], f"anders-{index}"))
        except AuthError as exc:
            refused.append(str(exc))

    threads = _in_threads(8, ask)
    assert provider.entered.wait(timeout=10)
    time.sleep(0.2)  # let the other requests arrive at the backend
    provider.release.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert refused == [_UNKNOWN] * 8
    assert provider.fetches == 2


def test_requests_arriving_together_at_an_expired_cache_share_one_fetch(
    signing_keys: dict[str, Any],
) -> None:
    provider = _Provider(signing_keys["k1.jwk"])
    provider.hold = True
    backend = _backend(provider, _Clock())
    accepted: list[str] = []

    def ask(_index: int) -> None:
        accepted.append(backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject)

    threads = _in_threads(8, ask)
    assert provider.entered.wait(timeout=10)
    time.sleep(0.2)  # let the other requests arrive at the backend
    provider.release.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert accepted == ["anna"] * 8
    assert provider.fetches == 1


def test_a_known_key_never_waits_for_a_fetch_that_is_under_way(
    signing_keys: dict[str, Any],
) -> None:
    """While the provider is slow to answer for an unknown key id, tokens of
    known keys are checked without delay."""

    backend, provider, _clock = _warm(signing_keys)
    provider.hold = True
    outcome: list[str] = []

    def unknown(_index: int) -> None:
        try:
            backend.authenticate(_rs256(signing_keys["k1"], "anders"))
        except AuthError as exc:
            outcome.append(str(exc))

    def known(_index: int) -> None:
        outcome.append(backend.authenticate(_rs256(signing_keys["k1"], "k1")).subject)

    (slow,) = _in_threads(1, unknown)
    assert provider.entered.wait(timeout=10)
    (fast,) = _in_threads(1, known)
    fast.join(timeout=5)
    try:
        assert not fast.is_alive(), "a token of a known key waited for the fetch"
        assert outcome == ["anna"]
    finally:
        provider.release.set()
        slow.join(timeout=10)
        fast.join(timeout=10)
    assert outcome == ["anna", _UNKNOWN]


# --- the shared HS256 secret ------------------------------------------------------


def _hs256(secret: str, **claims: Any) -> str:
    """A bearer header with an HS256 token signed with ``secret``."""

    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims(**claims)).encode())
    signature = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"Bearer {head}.{body}.{_b64(signature)}"


@pytest.mark.parametrize(
    "secret", ["kurz", "z" * (MIN_HS256_SECRET_BYTES - 1)], ids=["few-bytes", "one-byte-short"]
)
def test_a_shared_secret_below_the_minimum_stops_the_start(secret: str) -> None:
    with pytest.raises(ValueError) as refused:
        JwtAuthBackend(issuer=ISS, audience=AUD, hs256_secret=secret)

    message = str(refused.value)
    assert "PROCWORKS_JWT_HS256_SECRET" in message
    assert f"{len(secret)} bytes" in message
    assert f"at least {MIN_HS256_SECRET_BYTES}" in message
    assert "openssl rand" in message  # says how to make a sufficient one
    assert secret not in message  # the secret itself is never repeated


def test_a_shared_secret_of_exactly_the_minimum_is_accepted() -> None:
    assert MIN_HS256_SECRET_BYTES == 32
    secret = "z" * MIN_HS256_SECRET_BYTES
    backend = JwtAuthBackend(issuer=ISS, audience=AUD, hs256_secret=secret, now=lambda: NOW)

    assert backend.authenticate(_hs256(secret)).subject == "anna"
    with pytest.raises(AuthError, match="invalid token signature"):
        backend.authenticate(_hs256("y" * MIN_HS256_SECRET_BYTES))


def test_the_length_of_the_shared_secret_is_counted_in_bytes() -> None:
    sixteen_umlauts = "ä" * 16  # 32 bytes in UTF-8
    JwtAuthBackend(issuer=ISS, audience=AUD, hs256_secret=sixteen_umlauts)

    with pytest.raises(ValueError, match="31 bytes"):
        JwtAuthBackend(issuer=ISS, audience=AUD, hs256_secret="ä" * 15 + "a")


def _jwt_env(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setenv("PROCWORKS_AUTH", "jwt")
    monkeypatch.setenv("PROCWORKS_JWT_ISSUER", ISS)
    monkeypatch.setenv("PROCWORKS_JWT_AUDIENCE", AUD)
    monkeypatch.delenv("PROCWORKS_JWT_JWKS_URL", raising=False)
    monkeypatch.setenv("PROCWORKS_JWT_HS256_SECRET", secret)


def test_the_start_stops_for_a_short_secret_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _jwt_env(monkeypatch, "geheim")

    with pytest.raises(ValueError, match="PROCWORKS_JWT_HS256_SECRET is too short: 6 bytes"):
        create_auth_backend()


def test_blanks_around_the_secret_do_not_count_towards_its_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _jwt_env(monkeypatch, " " * 40 + "geheim" + " " * 40)

    with pytest.raises(ValueError, match="too short: 6 bytes"):
        create_auth_backend()


def test_the_start_goes_through_with_a_long_secret_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "0123456789abcdef0123456789abcdef0123456789abcdef"
    _jwt_env(monkeypatch, secret)

    backend = create_auth_backend()

    assert isinstance(backend, JwtAuthBackend)
    assert backend.authenticate(_hs256(secret, exp=4_102_444_800)).subject == "anna"
