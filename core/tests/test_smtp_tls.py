# SPDX-License-Identifier: BUSL-1.1
"""A notification leaves only over a connection to the *right* mail server.

The SMTP login and every notification go to the mail server only after it
has proven who it is. The sender

* checks the server's certificate and its name against the trusted
  certificate authorities of the system, or against the operator's own
  authority (``PROCWORKS_SMTP_CA_FILE``),
* sends nothing -- no login, no mail -- when that check fails,
* never falls back to an unencrypted login when the server offers no
  STARTTLS,
* skips the check only on the explicit ``PROCWORKS_SMTP_TLS_INSECURE=1``, and
  says so in the log at every start.

Only local sockets are used; the certificates are made for the test.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import re
import smtplib
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from operator_guides import installation_guide, quick_start

from procworks import mail_runtime
from procworks.mail_runtime import (
    MailMessage,
    SmtpMailSender,
    ca_file_problem,
    create_mail_sender,
)

#: OpenSSL's reasons for a failed check (``SSLCertVerificationError.verify_code``).
_UNKNOWN_ISSUER = {18, 19, 20, 21}  # self-signed / issuer not among the trusted ones
_IP_MISMATCH = 64


@dataclass(frozen=True)
class _Pki:
    """Files of a small certificate authority made for one test module."""

    ca: Path                # the authority's certificate (PEM)
    other_ca: Path          # an unrelated authority
    server: tuple[Path, Path]         # certificate + key, valid for 127.0.0.1
    wrong_name: tuple[Path, Path]     # same authority, valid for another host only


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(
    subject: str,
    key: ec.EllipticCurvePrivateKey,
    *,
    issuer: tuple[str, ec.EllipticCurvePrivateKey] | None,
    names: list[x509.GeneralName] | None,
) -> x509.Certificate:
    """A certificate valid for a day around now.

    :param issuer: ``(name, key)`` of the signing authority; ``None`` makes a
        self-signed authority certificate.
    :param names: subject alternative names of a server certificate.
    """

    now = dt.datetime.now(dt.UTC)
    issuer_name, issuer_key = issuer or (subject, key)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(hours=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
    )
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


def _write(folder: Path, stem: str, cert: x509.Certificate,
           key: ec.EllipticCurvePrivateKey | None = None) -> tuple[Path, Path]:
    cert_path, key_path = folder / f"{stem}.pem", folder / f"{stem}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    if key is not None:
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
    return cert_path, key_path


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> _Pki:
    folder = tmp_path_factory.mktemp("smtp-pki")
    ca_key, other_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    server_key, wrong_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    ca = _certificate("Test Mail CA", ca_key, issuer=None, names=None)
    other = _certificate("Unrelated CA", other_key, issuer=None, names=None)
    server = _certificate(
        "mail.test", server_key, issuer=("Test Mail CA", ca_key),
        names=[x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")])
    wrong = _certificate("elsewhere.test", wrong_key, issuer=("Test Mail CA", ca_key),
                         names=[x509.DNSName("elsewhere.test")])
    return _Pki(
        ca=_write(folder, "ca", ca)[0],
        other_ca=_write(folder, "other-ca", other)[0],
        server=_write(folder, "server", server, server_key),
        wrong_name=_write(folder, "wrong-name", wrong, wrong_key),
    )


@contextmanager
def _smtp_server(
    seen: list[str], *, cert: tuple[Path, Path] | None, offer_starttls: bool = True
) -> Iterator[int]:
    """A one-connection SMTP server that records what it is sent, and how.

    :param seen: filled with ``"plain:EHLO"``, ``"tls:AUTH"`` ... -- each
        command with the channel it arrived on -- plus ``"handshake-failed"``
        when the client gave up during the TLS handshake.
    :param cert: certificate and key the server presents after ``STARTTLS``.
    :param offer_starttls: announce ``STARTTLS`` (and accept it).
    :yields: the port (bound to 127.0.0.1).
    """

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def lines(conn: socket.socket) -> Iterator[bytes]:
        buffer = b""
        while True:
            while b"\n" not in buffer:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buffer += chunk
            line, _, buffer = buffer.partition(b"\n")
            yield line.rstrip(b"\r")

    def serve() -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        channel = "plain"
        try:
            conn.settimeout(5)
            conn.sendall(b"220 mail.test ESMTP\r\n")
            reader = lines(conn)
            in_data = False
            while (line := next(reader, None)) is not None:
                if in_data:
                    if line == b".":
                        in_data = False
                        seen.append(f"{channel}:message")
                        conn.sendall(b"250 2.0.0 accepted\r\n")
                    continue
                verb = line.split(b" ", 1)[0].upper().decode("ascii", "replace")
                seen.append(f"{channel}:{verb}")
                if verb == "EHLO":
                    offered = [b"mail.test", b"AUTH PLAIN"]
                    if offer_starttls and channel == "plain":
                        offered.append(b"STARTTLS")
                    conn.sendall(b"".join(
                        b"250" + (b" " if i == len(offered) - 1 else b"-") + part + b"\r\n"
                        for i, part in enumerate(offered)))
                elif verb == "STARTTLS" and offer_starttls and cert and channel == "plain":
                    conn.sendall(b"220 go ahead\r\n")
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(str(cert[0]), str(cert[1]))
                    try:
                        conn = context.wrap_socket(conn, server_side=True)
                    except OSError:  # the client refused the certificate
                        seen.append("handshake-failed")
                        return
                    channel, reader = "tls", lines(conn)
                elif verb == "AUTH":
                    conn.sendall(b"235 2.7.0 ok\r\n")
                elif verb == "DATA":
                    in_data = True
                    conn.sendall(b"354 go ahead\r\n")
                elif verb == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"250 ok\r\n")
        except OSError:
            return
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        listener.close()
        thread.join(5)


def _mail() -> MailMessage:
    return MailMessage(to=["a@example.org"], subject="s", body="b",
                       instance_id="i1", node_id="n1", schema_id="s1")


def _sender(
    port: int, *, use_tls: bool = True, ca_file: str | None = None, tls_insecure: bool = False
) -> SmtpMailSender:
    """A sender with a login, towards the local server on ``port``."""

    return SmtpMailSender(
        host="127.0.0.1", port=port, sender="pw@example.org", username="pw",
        password="mail-secret", use_tls=use_tls, ca_file=ca_file, tls_insecure=tls_insecure,
        timeout=2, total_timeout=5, ehlo_name="pw.example.org")


def _sent_in_the_clear(seen: list[str]) -> list[str]:
    """Everything that crossed the unencrypted channel besides the opening."""

    return [entry for entry in seen
            if entry.startswith("plain:") and entry not in ("plain:EHLO", "plain:STARTTLS",
                                                           "plain:QUIT", "plain:RSET")]


# --- the certificate is checked --------------------------------------------------------------


def test_a_server_with_an_unknown_certificate_gets_neither_login_nor_mail(pki: _Pki) -> None:
    """Negativ: the default trusts the system's authorities only; the test
    authority is none of them."""

    seen: list[str] = []
    with _smtp_server(seen, cert=pki.server) as port, \
            pytest.raises(ssl.SSLCertVerificationError) as refused:
        _sender(port).send(_mail())

    assert refused.value.verify_code in _UNKNOWN_ISSUER
    assert "handshake-failed" in seen
    assert not [entry for entry in seen if entry.startswith("tls:")]
    assert _sent_in_the_clear(seen) == []


def test_the_operators_own_authority_makes_the_server_trusted(pki: _Pki) -> None:
    """Positiv: with the authority's certificate the mail goes out, and the
    login travels inside the encrypted channel only."""

    seen: list[str] = []
    with _smtp_server(seen, cert=pki.server) as port:
        _sender(port, ca_file=str(pki.ca)).send(_mail())

    assert "tls:AUTH" in seen and "tls:message" in seen
    assert _sent_in_the_clear(seen) == []


def test_another_authority_does_not_make_the_server_trusted(pki: _Pki) -> None:
    """Negativ: the file names *the* authority -- a different one is no help."""

    seen: list[str] = []
    with _smtp_server(seen, cert=pki.server) as port, \
            pytest.raises(ssl.SSLCertVerificationError) as refused:
        _sender(port, ca_file=str(pki.other_ca)).send(_mail())

    assert refused.value.verify_code in _UNKNOWN_ISSUER
    assert "tls:AUTH" not in seen and _sent_in_the_clear(seen) == []


def test_a_certificate_for_another_host_is_refused(pki: _Pki) -> None:
    """Negativ, Grenzfall: signed by the trusted authority, but issued to a
    different server -- the name is part of the check."""

    seen: list[str] = []
    with _smtp_server(seen, cert=pki.wrong_name) as port, \
            pytest.raises(ssl.SSLCertVerificationError) as refused:
        _sender(port, ca_file=str(pki.ca)).send(_mail())

    assert refused.value.verify_code == _IP_MISMATCH
    assert "tls:AUTH" not in seen and _sent_in_the_clear(seen) == []


def test_a_failed_check_tells_the_operator_what_to_set(
    pki: _Pki, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="procworks.mail"), \
            _smtp_server(seen, cert=pki.server) as port, \
            pytest.raises(ssl.SSLCertVerificationError):
        _sender(port).send(_mail())

    hints = [r.getMessage() for r in caplog.records if "PROCWORKS_SMTP_CA_FILE" in r.getMessage()]
    assert len(hints) == 1
    assert "not sent" in hints[0]
    assert "mail-secret" not in caplog.text


# --- no fallback to an unencrypted login -----------------------------------------------------


def test_without_starttls_on_offer_the_login_is_never_sent(pki: _Pki) -> None:
    """Negativ: TLS is wanted, the server does not offer it -- the send fails
    instead of logging in over the open connection."""

    seen: list[str] = []
    with _smtp_server(seen, cert=None, offer_starttls=False) as port, \
            pytest.raises(smtplib.SMTPNotSupportedError, match="STARTTLS"):
        _sender(port).send(_mail())

    assert _sent_in_the_clear(seen) == []
    assert "plain:AUTH" not in seen


# --- the explicit exceptions -----------------------------------------------------------------


def test_the_insecure_switch_sends_without_the_check(pki: _Pki) -> None:
    """Positiv (ausdrückliche Ausnahme): encrypted, but towards whoever answers."""

    seen: list[str] = []
    with _smtp_server(seen, cert=pki.wrong_name) as port:
        _sender(port, tls_insecure=True).send(_mail())

    assert "tls:AUTH" in seen and "tls:message" in seen
    assert _sent_in_the_clear(seen) == []


def test_tls_switched_off_still_sends_as_before() -> None:
    """Bestand: ``use_tls=False`` (a relay without STARTTLS) keeps working."""

    seen: list[str] = []
    with _smtp_server(seen, cert=None, offer_starttls=False) as port:
        _sender(port, use_tls=False).send(_mail())

    assert "plain:AUTH" in seen and "plain:message" in seen


# --- the authority file ----------------------------------------------------------------------


def test_a_usable_authority_file_has_no_problem(pki: _Pki) -> None:
    assert ca_file_problem(str(pki.ca)) is None


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "cannot be read"),
        (b"", "holds no certificate in PEM form"),
        (b"not a certificate\n", "holds no certificate in PEM form"),
    ],
)
def test_an_unusable_authority_file_is_named_with_its_reason(
    tmp_path: Path, content: bytes | None, reason: str
) -> None:
    path = tmp_path / "ca.pem"
    if content is not None:
        path.write_bytes(content)

    problem = ca_file_problem(str(path))

    assert problem is not None
    assert problem.startswith("PROCWORKS_SMTP_CA_FILE ")
    assert reason in problem


def test_an_unusable_authority_file_stops_the_send_before_any_connection(tmp_path: Path) -> None:
    """Negativ: no file, no check -- and therefore no connection at all (the
    port below has no listener; a connection attempt would fail differently)."""

    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()

    with pytest.raises(ValueError, match="PROCWORKS_SMTP_CA_FILE cannot be read"):
        _sender(port, ca_file=str(tmp_path / "missing.pem")).send(_mail())


# --- settings from the environment -----------------------------------------------------------


@pytest.fixture
def smtp_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("PROCWORKS_SMTP_PORT", "PROCWORKS_SMTP_USER", "PROCWORKS_SMTP_PASSWORD",
                 "PROCWORKS_SMTP_TLS", "PROCWORKS_SMTP_CA_FILE", "PROCWORKS_SMTP_TLS_INSECURE",
                 "PROCWORKS_SMTP_EHLO_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROCWORKS_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("PROCWORKS_MAIL_FROM", "pw@example.org")
    return monkeypatch


def _start_messages(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "procworks.mail"]


def test_the_default_checks_the_certificate_and_logs_nothing(
    smtp_env: pytest.MonkeyPatch, pki: _Pki, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="procworks.mail"), \
            _smtp_server(seen, cert=pki.server) as port:
        smtp_env.setenv("PROCWORKS_SMTP_PORT", str(port))
        sender = create_mail_sender()
        assert _start_messages(caplog) == []
        with pytest.raises(ssl.SSLCertVerificationError):
            sender.send(_mail())

    assert "tls:message" not in seen


def test_the_authority_file_comes_from_the_environment(
    smtp_env: pytest.MonkeyPatch, pki: _Pki, caplog: pytest.LogCaptureFixture
) -> None:
    smtp_env.setenv("PROCWORKS_SMTP_CA_FILE", f"  {pki.ca}  ")
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="procworks.mail"), \
            _smtp_server(seen, cert=pki.server) as port:
        smtp_env.setenv("PROCWORKS_SMTP_PORT", str(port))
        create_mail_sender().send(_mail())

    assert _start_messages(caplog) == []
    assert "tls:message" in seen


def test_an_unusable_authority_file_is_reported_at_the_start_without_stopping_it(
    smtp_env: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    smtp_env.setenv("PROCWORKS_SMTP_CA_FILE", str(tmp_path / "missing.pem"))
    with caplog.at_level(logging.WARNING, logger="procworks.mail"):
        sender = create_mail_sender()

    assert isinstance(sender, SmtpMailSender)
    messages = _start_messages(caplog)
    assert len(messages) == 1
    assert messages[0][0] == logging.ERROR
    assert "PROCWORKS_SMTP_CA_FILE cannot be read" in messages[0][1]


@pytest.mark.parametrize("value", ["1", "true", "True"])
def test_the_insecure_switch_is_announced_at_every_start(
    smtp_env: pytest.MonkeyPatch, pki: _Pki, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    smtp_env.setenv("PROCWORKS_SMTP_TLS_INSECURE", value)
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="procworks.mail"), \
            _smtp_server(seen, cert=pki.server) as port:
        smtp_env.setenv("PROCWORKS_SMTP_PORT", str(port))
        create_mail_sender().send(_mail())

    messages = _start_messages(caplog)
    assert len(messages) == 1
    assert messages[0][0] == logging.WARNING
    assert "PROCWORKS_SMTP_TLS_INSECURE" in messages[0][1]
    assert "not checked" in messages[0][1]
    assert "tls:message" in seen


@pytest.mark.parametrize("value", ["", "0", "false", "ja", "yes", " "])
def test_only_an_explicit_yes_switches_the_check_off(
    smtp_env: pytest.MonkeyPatch, pki: _Pki, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    """Grenzfall: anything but the documented values leaves the check on."""

    smtp_env.setenv("PROCWORKS_SMTP_TLS_INSECURE", value)
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="procworks.mail"), \
            _smtp_server(seen, cert=pki.server) as port:
        smtp_env.setenv("PROCWORKS_SMTP_PORT", str(port))
        sender = create_mail_sender()
        assert _start_messages(caplog) == []
        with pytest.raises(ssl.SSLCertVerificationError):
            sender.send(_mail())

    assert "tls:message" not in seen


def test_a_login_without_tls_is_announced_at_the_start(
    smtp_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    smtp_env.setenv("PROCWORKS_SMTP_TLS", "0")
    smtp_env.setenv("PROCWORKS_SMTP_USER", "pw")
    smtp_env.setenv("PROCWORKS_SMTP_PASSWORD", "mail-secret")
    with caplog.at_level(logging.WARNING, logger="procworks.mail"):
        create_mail_sender()

    messages = _start_messages(caplog)
    assert len(messages) == 1
    assert messages[0][0] == logging.WARNING
    assert "PROCWORKS_SMTP_TLS=0" in messages[0][1] and "unencrypted" in messages[0][1]
    assert "mail-secret" not in caplog.text


def test_tls_off_without_a_login_logs_nothing(
    smtp_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    smtp_env.setenv("PROCWORKS_SMTP_TLS", "0")
    with caplog.at_level(logging.WARNING, logger="procworks.mail"):
        create_mail_sender()

    assert _start_messages(caplog) == []


def test_without_a_mail_server_nothing_is_checked_or_logged(
    smtp_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    smtp_env.delenv("PROCWORKS_SMTP_HOST")
    smtp_env.setenv("PROCWORKS_SMTP_TLS_INSECURE", "1")
    smtp_env.setenv("PROCWORKS_SMTP_CA_FILE", "/nowhere/ca.pem")
    with caplog.at_level(logging.WARNING, logger="procworks.mail"):
        sender = create_mail_sender()

    assert isinstance(sender, mail_runtime.NullMailSender)
    assert _start_messages(caplog) == []


# --- the bundled stack -----------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[2]
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_CERT_FOLDER = _REPO / "deploy" / "certs"

_needs_deploy = pytest.mark.skipif(not _COMPOSE.is_file(), reason="no deploy/")


@_needs_deploy
def test_the_stack_hands_both_settings_to_the_server_defaulting_to_checked() -> None:
    compose = _COMPOSE.read_text(encoding="utf-8")
    api = compose[compose.index("\n  api:\n"):compose.index("\n  web:\n")]

    assert '      PROCWORKS_SMTP_CA_FILE: "${PROCWORKS_SMTP_CA_FILE:-}"\n' in api
    assert '      PROCWORKS_SMTP_TLS_INSECURE: "${PROCWORKS_SMTP_TLS_INSECURE:-}"\n' in api
    # encryption itself stays on unless the operator says otherwise
    assert '      PROCWORKS_SMTP_TLS: "${PROCWORKS_SMTP_TLS:-1}"\n' in api


@_needs_deploy
def test_the_stack_gives_the_server_a_folder_for_the_operators_certificates() -> None:
    """The file named in the setting has to exist *inside* the container: the
    folder next to the Compose file is mounted read-only, and it is part of
    the delivery (a missing folder would be created by Docker, owned by root)."""

    compose = _COMPOSE.read_text(encoding="utf-8")
    api = compose[compose.index("\n  api:\n"):compose.index("\n  web:\n")]

    assert re.search(r"(?m)^      - \./certs:/certs:ro(\s|$)", api)
    note = _CERT_FOLDER / "README.txt"
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert "PROCWORKS_SMTP_CA_FILE=/certs/" in text
    assert "niemals private" in text


@pytest.mark.parametrize("guide", [quick_start(), installation_guide()],
                         ids=["quick-start", "installation-guide"])
def test_the_guides_say_that_the_certificate_is_checked_and_where_the_file_goes(
    guide: Path,
) -> None:
    if not guide.is_file():
        pytest.skip(f"{guide.name} is not part of this checkout")
    text = guide.read_text(encoding="utf-8")

    assert "Zertifikat des Mailservers wird geprüft" in text
    assert "PROCWORKS_SMTP_CA_FILE=/certs/" in text
    assert re.search(r"deploy[/\\]certs", text)
