
# Container image for the web GUI + reverse proxy (roadmap step 16).
# It bundles the static SPA assets into a Caddy image that also terminates TLS
# and reverse-proxies /api/* to the API server (see deploy/Caddyfile).
#
# Build context is the repository root so both web/ and deploy/ are available:
#   docker build -f web/Dockerfile -t procworks-web .
#
# ---------------------------------------------------------------------------
# Warum wir Caddy selbst uebersetzen (Entscheidung vom 2026-08-30)
# ---------------------------------------------------------------------------
# Frueher lag hier schlicht ``FROM caddy:2-alpine``. Das offizielle Laufzeit-
# Image bringt aber ein *fertig kompiliertes* /usr/bin/caddy mit, und dessen
# Go-Version altert zwischen zwei Caddy-Releases weiter. Am 2026-08-30 hing
# caddy:2-alpine seit dem 24.06. auf Go 1.26.3 fest; Trivy meldete 14 HIGH-Funde
# im Binary -- darunter DoS-Luecken in net/http (HTTP/2) und net/url, also genau
# im oeffentlich angebotenen Stack. Wir konnten daran nichts aendern und mussten
# sie in .trivyignore aussitzen; die Liste war so auf 13 Eintraege gewachsen und
# haette den naechsten Release blockiert.
#
# Das Bau-Image caddy:2-builder-alpine wird unabhaengig davon aktualisiert und
# trug zu diesem Zeitpunkt bereits Go 1.26.7. Ein Neu-Uebersetzen **derselben**
# Caddy-Version mit der neueren Toolchain raeumt alle stdlib-Funde ab, ohne am
# Verhalten irgendetwas zu aendern. Der Preis ist bewusst in Kauf genommen: Wir
# verantworten diesen Build jetzt selbst.
#
# Ergebnis, lokal verifiziert (nie ueber einen Release-Tag erproben!):
#   vorher  14 Funde (10 stdlib + 3 Module + 1 doppelt), 13 .trivyignore-Eintraege
#   nachher  0 Funde, .trivyignore leer
# Dazu: caddy version -> v2.11.4 (unveraendert), ``caddy validate`` gruen, SPA,
# Deep-Link-Fallback, /api-Weiterleitung und Sicherheits-Header im laufenden
# Container geprueft.
#
# ---------------------------------------------------------------------------
# Welche Caddy-Version ausgeliefert wird, steht hier (seit 2026-12)
# ---------------------------------------------------------------------------
# Beide ``FROM``-Zeilen nennen die volle Caddy-Version UND den Digest. Der
# Digest benennt genau ein Image: Jeder Bau dieses Stands uebersetzt dieselbe
# Caddy-Version mit derselben Go-Toolchain. Es ist der Digest des Image-INDEX
# (alle Architekturen), nicht der einer einzelnen Architektur -- der Release
# baut amd64 und arm64 aus denselben Zeilen. So nachsehen (Zeile "Digest:"):
#
#   docker buildx imagetools inspect caddy:2.11.9-builder-alpine
#   docker buildx imagetools inspect caddy:2.11.9-alpine
#
# Die beiden Zeilen haben VERSCHIEDENE Digests (es sind zwei Images), aber immer
# dieselbe Version. Dependabot folgt den Tags und hebt Version und Digest per
# Pull-Request an, auch wenn unter derselben Version nur neu gebaut wurde (so
# kommt eine neuere Go-Toolchain). Enthaelt ein Pull-Request nur eine der
# beiden Versionen, wird die CI rot: Dann die andere Zeile nachziehen.
#
# Auch die Go-Module stehen fest: Ihre Versionen ergeben sich allein aus der
# Caddy-Version und den Untergrenzen weiter unten, und Go vergleicht den Inhalt
# jedes Moduls mit der oeffentlichen Pruefsummen-Datenbank (sum.golang.org),
# bevor es ihn uebersetzt.
#
# Der Preis: Eine neue Caddy- oder Go-Fassung kommt nicht mehr von selbst mit
# dem naechsten Bau, sondern erst mit dem Pull-Request. Die Sicherheitsupdates
# des Betriebssystems spielt weiterhin jeder Bau ein (``apk -U upgrade``).
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Stufe 1: Caddy uebersetzen.
# ---------------------------------------------------------------------------
# ``--platform=$BUILDPLATFORM`` haelt diese Stufe auf der Architektur der
# Bau-Maschine, auch wenn fuer eine andere gebaut wird: Go **kreuz-uebersetzt**
# (GOOS/GOARCH), das braucht keine Emulation. Wuerde die Stufe stattdessen unter
# QEMU laufen, daempfte das den Go-Bau um ein Vielfaches -- bei einem Multi-Arch-
# Release also fuer jede zusaetzliche Architektur.
#
# TARGETOS/TARGETARCH setzt buildx automatisch; ohne Angabe baut ``go build``
# nativ, ein Ein-Architektur-Bau funktioniert also unveraendert.
#
# ACHTUNG: ``$BUILDPLATFORM`` kennt nur buildx. Der alte, abgekuendigte Bauer
# (``DOCKER_BUILDKIT=0``) bricht hier mit "invalid OS component" ab. Im CI liefert
# ``docker/setup-buildx-action`` es mit; lokal auf macOS: ``brew install
# docker-buildx`` (Homebrew legt das Plugin nach
# /opt/homebrew/lib/docker/cli-plugins, das ueber ``cliPluginsExtraDirs`` in
# ~/.docker/config.json gefunden wird). Danach baut ein einfaches ``docker build``
# wieder; fuer zwei Architekturen auf einmal braucht es einen Builder mit
# container-Treiber, siehe das Rezept in .trivyignore.
FROM --platform=$BUILDPLATFORM caddy:2.11.9-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS builder

ARG TARGETOS=linux
ARG TARGETARCH

WORKDIR /build

# main.go ist woertlich Caddys eigener Einstiegspunkt (cmd/caddy/main.go): das
# Kommando plus die Standard-Modulsammlung. Es entsteht dieselbe Binaerdatei wie
# im offiziellen Image -- keine Plugins, keine Abweichung im Funktionsumfang.
#
# Warum nicht ``xcaddy build``? Das waere der uebliche Weg, kann aber die
# Abhaengigkeits-Versionen nicht anheben: ``--with modul@version`` importiert das
# Modul zusaetzlich als *Plugin*, und golang.org/x/net hat gar kein Package im
# Wurzelpfad -- der Bau bricht mit "cannot find module providing package" ab
# (am 2026-08-30 genau so ausprobiert). Mit einem eigenen go.mod koennen wir
# ``go mod edit`` benutzen.
#
# Die Caddy-Version kommt aus ``CADDY_VERSION`` des Bau-Image, ist also an
# dessen Tag gebunden. Beide Stufen muessen deshalb dieselbe Version nennen
# (X.Y.Z-builder-alpine / X.Y.Z-alpine) -- sonst laege ein anderes Caddy im
# Image als das Laufzeit-Image erwartet.
#
# Die ``-require``-Angaben setzen **Untergrenzen** fuer Abhaengigkeiten, deren
# von Caddy gepinnte Version eine gemeldete Luecke hat (x/net, x/text, x/crypto,
# grpc, klauspost/compress). Sie altern mit: Am 2026-09-09 liess der
# Release-Scan v1.16.2 auffliegen (CVE-2026-56854 CRITICAL in x/crypto,
# CVE-2026-84304 und CVE-2026-84445 HIGH in grpc) -- die Untergrenzen von damals waren eingeholt worden. Genau dafuer
# sind sie da: anheben statt in die Ausnahmeliste eintragen.
# Sicherheitsgrund der aktuellen Untergrenzen (Stand 2026-12-30, Caddy v2.11.9
# verlangt selbst weniger): x/net v0.64.0 behebt CVE-2026-97044 (HIGH) und
# CVE-2026-97047 und enthaelt die Korrekturen der frueheren Untergrenzen
# (CVE-2026-78661 ab v0.62.0, CVE-2026-78669 ab v0.60.0); klauspost/compress
# v1.20.2 behebt CVE-2026-116591 (HIGH). Nicht entfernen, solange Caddy selbst
# weniger verlangt. Welche Version im Ergebnis steckt, zeigt
# ``caddy build-info`` im fertigen Image.
#
# WICHTIG: ``go mod edit -require``, **nie** ``go get modul@version``. ``go get``
# setzt genau diese Version und stuft dafuer auch herab -- samt allem, was die
# hoehere Version brauchte. Am 2026-10-07 brach so der Release v1.32.1: Caddys
# Abhaengigkeiten verlangten inzwischen x/net v0.59.0, ``go get x/net@v0.58.0``
# stufte herab, cel-go fiel aus go.sum, und der Bau scheiterte. ``-require``
# traegt dagegen nur eine Anforderung des eigenen Moduls ein; Gos
# Versionsauswahl nimmt das **Maximum** aller Anforderungen, das anschliessende
# ``go mod tidy`` uebernimmt es. Verlangt Caddy schon mehr, bleibt dessen
# Version, und unsere Zeile ist wirkungslos -- sie darf dann entfallen.
#
# Die Schlusszeile prueft die Bau-Information des Ergebnisses statt es
# auszufuehren -- beim Kreuz-Uebersetzen laesst sich das Binary hier gar nicht
# starten. Sie schlaegt fehl, wenn eine andere Caddy-Version eingebaut wurde
# als die des Bau-Image. Dass beide Stufen dieselbe Version nennen, prueft der
# Waechter in core/tests/test_container_images.py.
RUN printf '%s\n' \
      'package main' \
      '' \
      'import (' \
      '	caddycmd "github.com/caddyserver/caddy/v2/cmd"' \
      '' \
      '	// Die Standard-Modulsammlung -- identisch zum offiziellen Image.' \
      '	_ "github.com/caddyserver/caddy/v2/modules/standard"' \
      ')' \
      '' \
      'func main() { caddycmd.Main() }' > main.go \
    && go mod init procworks/caddy \
    && go get "github.com/caddyserver/caddy/v2@${CADDY_VERSION}" \
    && go mod tidy \
    && go mod edit \
         -require=golang.org/x/net@v0.64.0 \
         -require=golang.org/x/text@v0.41.0 \
         -require=golang.org/x/crypto@v0.55.0 \
         -require=google.golang.org/grpc@v1.83.2 \
         -require=github.com/klauspost/compress@v1.20.2 \
    && go mod tidy \
    && GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" go build -trimpath -o /usr/bin/caddy . \
    && go version -m /usr/bin/caddy \
         | grep -q "github.com/caddyserver/caddy/v2[[:space:]]\+${CADDY_VERSION}\b" 

# ---------------------------------------------------------------------------
# Stufe 2: Laufzeit.
# ---------------------------------------------------------------------------
# Basis bleibt das offizielle Laufzeit-Image: Es bringt Verzeichnisse (/config,
# /data), Umgebungsvariablen, Ports, CMD und Labels mit, die wir sonst von Hand
# nachbauen muessten. Ersetzt wird nur das Binary.
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0

# Apply available OS security patches on top of the pinned base image
# (e.g. OpenSSL CVE fixes that ship ahead of a new caddy image).
RUN apk --no-cache -U upgrade

# Vier Stammzertifikate ausdruecklich nicht vertrauen (seit 2026-11-27), wie im
# API-Image (Begruendung in core/Dockerfile): Alpines ``ca-certificates``
# 20261020 liefert emSign Root CA G1 noch aus. Caddy nutzt den Speicher fuer
# ACME (Let's Encrypt) im HTTPS-Modus. Abwaehlen per ``!`` in
# /etc/ca-certificates.conf, Speicher neu erzeugen, dann pruefen: Der Inhalt
# keines der vier Zertifikate steht noch im Buendel, und das Buendel ist nicht
# leer. ENTFERNEN, sobald Alpine sie selbst nicht mehr ausliefert.
RUN sed -i -E 's#^(mozilla/emSign_(Root_CA_-_G1|Root_CA_-_C1|ECC_Root_CA_-_C3|ECC_Root_CA_-_G3)\.crt)$#!\1#' /etc/ca-certificates.conf \
    && update-ca-certificates --fresh > /dev/null 2>&1 \
    && bundle="$(tr -d '\n' < /etc/ssl/certs/ca-certificates.crt)" \
    && [ "$(grep -c 'BEGIN CERTIFICATE' /etc/ssl/certs/ca-certificates.crt)" -gt 100 ] \
    && for name in emSign_Root_CA_-_G1 emSign_Root_CA_-_C1 emSign_ECC_Root_CA_-_C3 emSign_ECC_Root_CA_-_G3; do \
         source="/usr/share/ca-certificates/mozilla/$name.crt"; \
         [ -f "$source" ] || continue; \
         body="$(sed '/-----/d' "$source" | tr -d '\n')"; \
         case "$bundle" in *"$body"*) echo "weiterhin vertrauenswuerdig: $name" >&2; exit 1;; esac; \
       done

# Das selbst uebersetzte Binary ueberschreibt das mitgelieferte -- am **selben
# Pfad**. Das ist wichtig: Ein *geloeschtes* Sprachpaket wuerde der Scanner
# weitertragen (siehe die Begruendung des zweistufigen API-Bau in
# core/Dockerfile), ein an derselben Stelle ersetztes Binary dagegen nicht --
# Trivy findet genau ein gobinary-Ziel und liest dessen Build-Info. Am
# 2026-08-30 verifiziert.
COPY --from=builder /usr/bin/caddy /usr/bin/caddy

# Static single-page app assets. The build recipe itself (this file) must not be
# served as /Dockerfile: the root .dockerignore excludes it where it exists, and
# the rm covers builds from a checkout without that file (e.g. docker compose
# --build in the release repo). Caddy serves /srv, not the image layers.
COPY web/ /srv/
RUN rm -f /srv/Dockerfile

# Reverse-proxy + TLS + static-serving configuration.
COPY deploy/Caddyfile /etc/caddy/Caddyfile

EXPOSE 80 443
