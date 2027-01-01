
# Container image for the procworks API server (roadmap step 16).
# Build context is the core/ directory:
#   docker build -t procworks-api core/
#
# The image is stateless; point it at PostgreSQL via DATABASE_URL. On start the
# entrypoint applies Alembic migrations (when DATABASE_URL is set) and then
# launches Uvicorn. Without DATABASE_URL the API runs against the in-memory
# stores (demo only, no durability).
#
# ZWEISTUFIGER BAU (seit 2026-08-02). Warum der Aufwand:
#
# Das frühere einstufige Image liess das gesamte Bau-Werkzeug im Laufzeit-Layer
# liegen -- pip, setuptools und alles, was pip zum Installieren kurzzeitig
# anlegt. Genutzt wird davon zur Laufzeit nichts: der Container startet Alembic
# und Uvicorn, sonst nichts. Es war damit reine Angriffsfläche, und der
# Release-Scan meldete daraus HIGH-Funde (CVE-2025-47273 in setuptools,
# GHSA-6v7p-g79w-8964 im pip-eigenen msgpack), die sich einstufig nicht
# abstellen liessen: Ein Loeschen in einer spaeteren Schicht half nicht, weil
# der Scanner das Paket aus der frueheren Schicht weitertraegt (in v1.9.2
# nachgewiesen -- im Dateisystem lag nur die gepatchte Fassung, gemeldet wurde
# trotzdem die alte). Beide Funde sind mit diesem Umbau verschwunden, ihre
# Ausnahmen in .trivyignore wurden deshalb geloescht.
#
# Genau das loest die Zweistufigkeit: Was in der Bau-Stufe entsteht und dort
# wieder verschwindet, ist in **keiner** Schicht des Endimage enthalten -- die
# Bau-Stufe wird komplett verworfen, kopiert wird nur das fertige venv. Das ist
# der Unterschied zwischen "geloescht" und "nie dagewesen".

# ---------------------------------------------------------------------------
# Stufe 1: Bauen. Alles, was zum Installieren noetig ist, bleibt hier.
# ---------------------------------------------------------------------------
#
# BASIS-IMAGE PER DIGEST (seit 2026-12). Jeder Bau dieses Stands geht vom
# selben Basis-Image aus: Der Digest hinter dem Tag benennt genau ein Image.
# Es ist der Digest des Image-INDEX (alle Architekturen), nicht der einer
# einzelnen Architektur: Der Release baut amd64 und arm64 aus derselben
# Zeile. So nachsehen:
#
#   docker buildx imagetools inspect python:3.12-slim     (Zeile "Digest:")
#
# Der Tag bleibt davor stehen: fuer den Leser, und weil Dependabot ihm folgt
# und den Digest per Pull-Request anhebt, sobald die Registry unter dem Tag
# ein neueres Image fuehrt. Beide Stufen muessen denselben Digest tragen.
#
# Der Preis: Eine neuere Python-Fassung des Basis-Image kommt nicht mehr von
# selbst mit dem naechsten Bau, sondern erst mit diesem Pull-Request. Die
# Sicherheitsupdates des Betriebssystems bleiben davon unberuehrt -- die
# spielt ``apt-get upgrade`` in der Laufzeit-Stufe bei jedem Bau ein.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Erst die Metadaten, dann die Quellen -- so bleibt die teure Installations-
# schicht im Cache, solange sich nur der Code aendert.
COPY pyproject.toml README.md requirements-image.txt requirements-build.txt ./
COPY src ./src

# In ein eigenstaendiges venv installieren, damit Stufe 2 genau ein Verzeichnis
# uebernehmen muss.
#
# ``setuptools`` wird bewusst *nicht* installiert: Seit Python 3.12 legt ``venv``
# es nicht mehr von selbst an, und gebraucht wird es hier nicht -- das Paket
# selbst baut mit hatchling, alle Abhaengigkeiten kommen als Wheel. Nicht
# installieren ist besser als nachtraeglich loeschen: ein ``rm`` auf das
# Verzeichnis liesse ``distutils-precedence.pth`` zurueck, die beim
# Interpreterstart ``_distutils_hack`` laedt und dann ins Leere greift.
#
# Belegt vor dem Umbau: nach dem Import saemtlicher Laufzeitmodule (fastapi,
# uvicorn, sqlalchemy, alembic, psycopg, pydantic, networkx) ist weder
# ``setuptools`` noch ``pkg_resources`` geladen; click nennt pkg_resources nur
# noch im Docstring und nutzt seit 8.0 importlib.metadata. Wer eine
# Abhaengigkeit ergaenzt, die pkg_resources *importiert*, muss das erneut
# pruefen -- der Fehler faellt sonst erst beim Start des Containers auf.
#
# NUR DATEIEN, DEREN INHALT FESTSTEHT (seit 2026-12). Zwei Dateien legen fest,
# was beim Bau geladen wird -- jede nennt je Paket die exakte Version UND die
# SHA-256-Hashes der Release-Dateien:
#
#   requirements-build.txt   pip selbst und das Bau-Backend (hatchling)
#   requirements-image.txt   die Laufzeitpakete des Image
#
# Seit 2026-11-27 standen die *Versionen* fest (``pip install -c`` mit der
# CI-Sperrdatei): Vorher loeste der Bau frei auf -- am 2026-10-09 lag so
# SQLAlchemy 2.1.4 im Image, waehrend die CI 2.1.0 pruefte, und unter PostgreSQL
# hing jede Anlage (``rowcount == -1``). Seit 2026-12 steht zusaetzlich der
# *Inhalt* fest -- der der Laufzeitpakete ebenso wie der von pip und dem
# Bau-Backend. In beiden Installationsschritten gilt:
#
#   --require-hashes   pip lehnt jede Datei ab, deren Inhalt nicht in der Liste
#                      steht, und jedes Paket, das die Liste nicht nennt -- die
#                      Liste ist vollstaendig, oder der Bau bricht ab.
#   --only-binary      nur fertige Wheels; beim Bau wird nichts aus
#                      Quelltext uebersetzt.
#
# Der Ablauf im Einzelnen:
#
# 1. /opt/build: eine Umgebung nur fuer die Werkzeuge. Das pip des Basis-Image
#    installiert dort das festgelegte pip und hatchling -- mit Hash-Pruefung.
# 2. procworks wird zu einem Wheel gebaut, ``--no-build-isolation``: mit
#    genau dem hatchling aus Schritt 1. pip laedt fuer diesen Schritt nichts
#    nach.
# 3. /opt/venv entsteht OHNE pip (``--without-pip``). Das pip aus /opt/build
#    installiert von aussen hinein (``--python``). Im venv, das ausgeliefert
#    wird, hat es pip damit nie gegeben -- vorher wurde es am Ende per ``rm``
#    entfernt.
# 4. Das eigene Wheel kommt mit ``--no-deps --no-index`` dazu: ohne
#    Abhaengigkeitsaufloesung und ohne Paketindex. Ins venv gelangt damit nur,
#    was Schritt 3 mit Hash-Pruefung installiert hat, und dieses Wheel.
# 5. ``pip check``, dann der Abgleich: Die installierten Pakete (ohne procworks
#    selbst) muessen nach Name und Version genau requirements-image.txt
#    entsprechen. Jede Abweichung bricht den Bau mit dem Paketnamen ab.
#
# Dieselben beiden Dateien installiert die CI vor ihren Tests, im selben Modus
# -- geprueft wird also, was ausgeliefert wird. Der Preis ist derselbe wie seit
# 2026-11-27: Ein Sicherheitsfix einer Bibliothek kommt nicht von selbst,
# sondern ueber diese Dateien (Dependabot hebt Version und Hashes gemeinsam an;
# Rezept zum Neuerzeugen in ihrem Kopf).
RUN python -m venv /opt/build \
    && /opt/build/bin/pip install --require-hashes --only-binary=:all: -r requirements-build.txt \
    && /opt/build/bin/pip wheel --no-deps --no-build-isolation --wheel-dir /tmp/wheel . \
    && python -m venv --without-pip /opt/venv \
    && /opt/build/bin/pip --python /opt/venv/bin/python install --require-hashes --only-binary=:all: -r requirements-image.txt \
    && /opt/build/bin/pip --python /opt/venv/bin/python install --no-deps --no-index /tmp/wheel/procworks-*.whl \
    && /opt/build/bin/pip --python /opt/venv/bin/python check \
    && /opt/venv/bin/python -c "import importlib.metadata as m, re, sys; n = lambda s: re.sub(r'[-_.]+', '-', s).lower(); want = {(n(a), b) for a, b in (l.split()[0].split('==') for l in open('requirements-image.txt') if re.match(r'[A-Za-z0-9][^ ]*==', l))}; have = {(n(d.metadata['Name']), d.version) for d in m.distributions()}; have = {i for i in have if i[0] != 'procworks'}; diff = sorted(want ^ have); sys.exit('Image weicht von requirements-image.txt ab: ' + ', '.join(a + '==' + b for a, b in diff)) if diff else None; sys.exit('requirements-image.txt ist leer') if not want else None"

# ---------------------------------------------------------------------------
# Stufe 2: Laufzeit. Enthaelt den Interpreter, das fertige venv und die App.
# ---------------------------------------------------------------------------
# Derselbe Digest wie in Stufe 1 (Begruendung dort).
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime

# Do not buffer stdout/stderr; no .pyc files in the container layer.
# PATH stellt das venv voran, damit ``python``, ``uvicorn`` und ``alembic``
# ohne absolute Pfade greifen (der Entrypoint ruft ``alembic upgrade head``).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Verfuegbare Sicherheitsupdates des Basis-Image einspielen -- dasselbe Vorgehen
# wie im Web-Image (``apk --no-cache -U upgrade``), nur fuer Debian. Noetig, weil
# ``python:3.12-slim`` zwischen zwei Neubauten hinter den Debian-Sicherheits-
# aktualisierungen zurueckbleibt: Am 2026-08-30 meldete Trivy zehn HIGH-Funde in
# ``util-linux`` (CVE-2026-53612..53615) und ``openssl`` (CVE-2026-14456) des
# Basis-Image, fuer die Debian laengst gepatchte Pakete ausliefert.
#
# Anders als bei Sprachpaketen (siehe die Begruendung des zweistufigen Baus oben)
# wirkt ein In-Place-Upgrade hier auch fuer den Scanner: Trivy liest fuer
# OS-Pakete die dpkg-Datenbank des *Endimage*, nicht die Schichthistorie.
# Verifiziert am 2026-08-30 -- vor dieser Schicht 40 Funde, danach 0.
#
# ``--no-install-recommends`` haelt das Image schlank; die Paketlisten werden in
# derselben Schicht wieder entfernt, damit sie nicht im Endimage landen.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# VIER STAMMZERTIFIKATE AUSDRUECKLICH NICHT VERTRAUEN (seit 2026-11-27).
# emSign Root CA G1/C1 und emSign ECC Root CA G3/C3 gelten als unsicher: Ihre
# Zwischenzertifikate haben kompromittierte Schluessel, ``certifi`` hat sie mit
# 2026.10.18 entfernt. Debians ``ca-certificates`` (20250419+deb13u1, zu
# diesem Zeitpunkt die neueste Fassung) liefert drei davon noch aus, und ein
# ``apt-get upgrade`` aendert daran nichts. Ausgehende TLS-Verbindungen der API
# (Webhooks, Push, OIDC-Schluesselabruf, OData) nutzen genau diesen Speicher.
#
# Der vorgesehene Debian-Weg: den Eintrag in /etc/ca-certificates.conf mit
# ``!`` abwaehlen und den Speicher neu erzeugen. Danach prueft Python per
# SHA-256-Fingerabdruck, dass keines der vier Zertifikate mehr geladen wird --
# und dass ueberhaupt ein Speicher geladen wurde (mehr als 100 Zertifikate).
# ENTFERNEN, sobald Debian die Zertifikate selbst nicht mehr ausliefert (die
# Pruefung bleibt dann sinnvoll, der sed wird wirkungslos).
RUN sed -i -E 's#^(mozilla/emSign_(Root_CA_-_G1|Root_CA_-_C1|ECC_Root_CA_-_C3|ECC_Root_CA_-_G3)\.crt)$#!\1#' /etc/ca-certificates.conf \
    && update-ca-certificates --fresh > /dev/null \
    && python -c "import hashlib, ssl, sys; loaded = {hashlib.sha256(c).hexdigest() for c in ssl.create_default_context().get_ca_certs(binary_form=True)}; distrusted = {'bc4d809b15189d78db3e1d8cf4f9726a795da1643ca5f1358e1ddb0edc0d7eb3', '86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b', '125609aa301da0a249b97a8239cb6a34216f44dcac9f3954b14292f2e8c8608f', '40f6af0346a99aa1cd1d555a4e9cce62c7f9634603ee406615833dc8c8d00367'}; left = sorted(distrusted & loaded); sys.exit('weiterhin vertrauenswuerdig: ' + ', '.join(left)) if left else None; sys.exit('Zertifikatsspeicher nicht geladen') if len(loaded) <= 100 else None"

# Das Bau-Werkzeug des Basis-Image selbst: pip liegt dort aus ``--with-ensurepip``
# und wird zur Laufzeit ebenso wenig gebraucht. Entfernen ist Haertung -- nach
# einer Codeausfuehrungsluecke laesst sich nichts mehr nachinstallieren.
#
# Anders als beim frueheren einstufigen Bau wirkt die Loeschung hier auch fuer
# den Scanner: verifiziert am 2026-08-02 mit ``trivy image --severity
# HIGH,CRITICAL --ignore-unfixed`` gegen das lokal gebaute Image -- 0 Funde, und
# als python-pkg-Ziele erscheinen ausschliesslich die venv-Pakete. Weder
# ``site-packages/pip`` noch das darin gebuendelte ``msgpack`` tauchen ueberhaupt
# noch auf. Der Unterschied zum Vorgaengerversuch: dort lag die alte Fassung in
# einer *frueheren* Schicht derselben Stufe, hier existiert sie im Endimage nie.
RUN rm -rf /usr/local/lib/python*/site-packages/pip \
           /usr/local/lib/python*/site-packages/pip-*.dist-info \
           /usr/local/lib/python*/ensurepip \
           /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.* \
           /root/.cache

COPY --from=builder /opt/venv /opt/venv

# Migrations + Alembic config are needed at runtime for the entrypoint.
COPY alembic.ini ./
COPY migrations ./migrations
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Run as a non-root user.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8000

# Lightweight liveness probe against the public /health endpoint.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health').status==200 else 1)"

ENTRYPOINT ["docker-entrypoint.sh"]
# DER KOPF EINER ANFRAGE IST BEGRENZT (Anfragezeile und Kopfzeilen, 64 KiB).
# Was groesser ist, lehnt der Server mit 400 ab, bevor die Anwendung gefragt
# wird; der Speicherbedarf bleibt gleich. Beides gehoert zusammen:
#
#   --http h11                         der HTTP-Parser, der eine solche Grenze
#                                      kennt (ohne Angabe waehlt uvicorn einen
#                                      anderen, sobald er installiert ist)
#   --h11-max-incomplete-event-size    die Grenze in Bytes
#
# 64 KiB lassen Platz fuer einen Firmen-Login: ein Token von 20 KiB und noch
# einmal so viel an Cookies. Der Rumpf einer Anfrage zaehlt hier nicht mit, fuer
# ihn gilt allein PROCWORKS_MAX_BODY_BYTES. Wer den Startbefehl ersetzt
# (Compose, Kubernetes), uebernimmt beide Schalter; geprueft von
# tests/test_request_head_limit.py.
CMD ["uvicorn", "procworks.api:app", "--host", "0.0.0.0", "--port", "8000", "--http", "h11", "--h11-max-incomplete-event-size", "65536"]
