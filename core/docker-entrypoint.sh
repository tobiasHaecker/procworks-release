#!/bin/sh
# SPDX-License-Identifier: BUSL-1.1
# Entrypoint for the procworks API container.
#
# When DATABASE_URL is set, apply Alembic migrations before serving so the
# schema, instance and audit_event tables exist (durable persistence). Without
# DATABASE_URL the API uses the in-memory stores and no migration is needed.
set -e

# The bundled Compose stack hands the database account over in parts
# (PROCWORKS_DB_HOST/_PORT/_NAME/_USER/_PASSWORD) instead of one URL: a
# password written into a URL as it is breaks the URL as soon as it contains
# @ : / % # or ?. Build DATABASE_URL here, with user and password
# percent-encoded, and let it replace whatever DATABASE_URL was handed over.
#   * Only when PROCWORKS_DB_HOST is set; otherwise (Kubernetes, plain
#     `docker run`) a given DATABASE_URL is used unchanged.
#   * Host, port and database name are taken as they are and therefore
#     checked: a value that could carry further URL parts stops the start.
#     So does a missing user. The message names the variable, never a value.
#   * An empty password is allowed (the URL then has none).
# A failure ends the script (set -e) -- the server never starts with a
# half-built URL or, worse, without a database.
if [ -n "${PROCWORKS_DB_HOST:-}" ]; then
    DATABASE_URL="$(python -c '
import os
import re
import sys
from urllib.parse import quote

env = os.environ


def checked(name, pattern, default=""):
    value = env.get(name) or default
    if not re.fullmatch(pattern, value):
        sys.exit(f"{name} is missing or contains characters that are not allowed there")
    return value


host = checked("PROCWORKS_DB_HOST", r"[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\]")
port = checked("PROCWORKS_DB_PORT", r"[0-9]{1,5}", "5432")
name = checked("PROCWORKS_DB_NAME", r"[A-Za-z0-9_.-]+", "procworks")
user = checked("PROCWORKS_DB_USER", r"(?s).+")
password = env.get("PROCWORKS_DB_PASSWORD", "")
account = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
print(f"postgresql+psycopg://{account}@{host}:{port}/{name}")
')"
    export DATABASE_URL
fi

if [ -n "${DATABASE_URL:-}" ]; then
    echo "DATABASE_URL is set - applying Alembic migrations..."
    alembic upgrade head
else
    echo "DATABASE_URL is not set - using in-memory stores (no durability)."
fi

# An own proxy in front of the stack is named once, in CADDY_TRUSTED_PROXIES
# (addresses or networks, separated by spaces) for the bundled web server. The
# API has to believe the same proxies and, in addition, the web server itself,
# which reaches it from the container network -- and nobody else: with its
# default ("private") every computer of the internal network would count as a
# proxy. So PROCWORKS_TRUSTED_PROXIES follows, unless the operator set it.
#   * Without CADDY_TRUSTED_PROXIES nothing happens here.
#   * The container network is read from the network table of this container
#     (every network it is directly connected to). Without a readable table the
#     default stays, with a message: leaving the web server out would count all
#     users as one address.
#   * private_ranges (all internal networks) becomes "private", its equivalent.
#   * An entry that is no address or network ends the script; the web server
#     could not start with it either. The message names its position, never what
#     stands there: a value in the wrong line may be a password.
if [ -n "${CADDY_TRUSTED_PROXIES:-}" ] && [ -z "${PROCWORKS_TRUSTED_PROXIES:-}" ]; then
    _follow="$(python -c '
import ipaddress
import os
import socket
import struct
import sys

entries = []
for position, entry in enumerate(os.environ["CADDY_TRUSTED_PROXIES"].split(), start=1):
    try:
        entries.append("private" if entry == "private_ranges"
                       else str(ipaddress.ip_network(entry, strict=False)))
    except ValueError:
        sys.exit(f"CADDY_TRUSTED_PROXIES: entry {position} is no IP address or network "
                 "(several are separated by spaces)")


def connected():
    """The networks this container is directly connected to."""
    def ipv4(word):
        return socket.inet_ntoa(struct.pack("=I", int(word, 16)))
    with open("/proc/net/route", encoding="ascii") as table:
        for line in list(table)[1:]:
            _, target, gateway, _, _, _, _, mask, *_ = line.split()
            if int(gateway, 16) == 0 and int(mask, 16) != 0:
                yield f"{ipv4(target)}/{ipv4(mask)}"
    try:
        with open("/proc/net/if_inet6", encoding="ascii") as table:
            for line in table:
                address, _, length, scope, _, name = line.split()
                if scope == "00" and name != "lo":
                    yield f"{ipaddress.IPv6Address(int(address, 16))}/{int(length, 16)}"
    except FileNotFoundError:
        pass  # no IPv6


try:
    own = [str(ipaddress.ip_network(network, strict=False)) for network in connected()]
except (OSError, ValueError):
    own = []
if entries and not own:
    print("The container network is not readable - PROCWORKS_TRUSTED_PROXIES keeps its "
          "default (every private address counts as a proxy). Set it explicitly.",
          file=sys.stderr)
elif entries:
    print(",".join(entries + own))
')"
    if [ -n "$_follow" ]; then
        PROCWORKS_TRUSTED_PROXIES="$_follow"
        export PROCWORKS_TRUSTED_PROXIES
        echo "Trusted proxies follow CADDY_TRUSTED_PROXIES: $PROCWORKS_TRUSTED_PROXIES"
    fi
fi

# The client address for the login lock: ProcWorks reads X-Forwarded-For
# itself, and believes it only from the proxies named in
# PROCWORKS_TRUSTED_PROXIES. uvicorn would evaluate the header first, for every
# local peer (FORWARDED_ALLOW_IPS), and replace the client address with it --
# its setting, not PROCWORKS_TRUSTED_PROXIES, would then decide. So uvicorn's
# own evaluation is off unless the operator sets UVICORN_PROXY_HEADERS (or
# passes --proxy-headers, which wins over the variable).
: "${UVICORN_PROXY_HEADERS:=false}"
export UVICORN_PROXY_HEADERS

exec "$@"
