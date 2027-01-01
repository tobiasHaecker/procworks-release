# SPDX-License-Identifier: BUSL-1.1
"""A licensor key that verifies nothing is said at the start, once.

Licensing is in force as soon as the key is set, readable or not, and stays
so. Without a word nobody would know why a valid licence pack is refused. The
line names the setting, the reason and what follows, never the text.
"""

from __future__ import annotations

import sys
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from fastapi.testclient import TestClient
from test_licensing import _keypair, _sign_pack, _token

from procworks import api
from procworks.licensing import InMemoryLicenseStore, LicenseError, LicenseManager

_SETTING = "PROCWORKS_LICENSE_PUBKEY"
_MARK = "Kq7wTz9RbN"


def _notes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str | None
) -> list[str]:
    """Start the server with ``key``; the lines about it."""

    if key is None:
        monkeypatch.delenv(_SETTING, raising=False)
    else:
        monkeypatch.setenv(_SETTING, key)
    manager = LicenseManager(InMemoryLicenseStore(), pubkey_pem=key)
    monkeypatch.setattr(api, "_license", manager)
    with caplog.at_level("WARNING"), TestClient(api.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/license/status").json()["enforced"] is bool(key)
    return [r.getMessage() for r in caplog.records if _SETTING in r.getMessage()]


def _other_kind_of_key() -> str:
    key = generate_private_key(SECP256R1()).public_key()
    return key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


def _private_key() -> str:
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        (_MARK, "cannot be read as a public key in PEM form"),
        ("  ", "(it is set but empty): the key cannot be read"),
        (f'"{_MARK}"', "(it is written with quotation marks): the key cannot be read"),
        (_keypair()[1].replace("\n", "\\n"), "cannot be read as a public key in PEM form"),
        (_private_key(), "cannot be read as a public key in PEM form"),
        (_other_kind_of_key(), "is not an Ed25519 key"),
    ],
    ids=["text", "blanks", "quoted", "line breaks as text", "private key", "other kind"],
)
def test_a_key_that_verifies_nothing_is_reported_once_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str, reason: str
) -> None:
    [note] = _notes(monkeypatch, caplog, key)

    assert note.startswith(f"Invalid {_SETTING}") and reason in note
    assert "no licence pack can be accepted" in note and "restart the server" in note
    entered = "".join(line for line in key.splitlines() if "KEY-----" not in line).strip()
    assert not [
        entered[i : i + 8] for i in range(len(entered) - 7) if entered[i : i + 8] in caplog.text
    ]
    # In force, strict and with the free places, as before.
    manager = api._license
    assert manager.enforced and manager.total_slots() == 3
    priv, _pub = _keypair()
    with pytest.raises(LicenseError):
        manager.activate(_token(_sign_pack(priv, expires_at=time.time() + 3600)))


def test_a_usable_key_and_none_at_all_are_not_worth_a_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    priv, pub = _keypair()
    for key in (pub, f"\n{pub}\n", None, ""):
        assert _notes(monkeypatch, caplog, key) == []
    manager = LicenseManager(InMemoryLicenseStore(), pubkey_pem=pub)
    manager.activate(_token(_sign_pack(priv, slots=5, expires_at=time.time() + 3600)))
    assert manager.total_slots() == 8


def test_without_the_package_that_reads_keys_the_line_names_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pem = _keypair()[1]
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.serialization", None)
    [note] = _notes(monkeypatch, caplog, pem)
    assert "the package 'cryptography' is not installed" in note
