#!/bin/sh
# SPDX-License-Identifier: BUSL-1.1
# ProcWorks -- Selbsttest einer Installation (Docker-Compose-Stack).
#
# Prueft nach `docker compose -f deploy/docker-compose.full.yml up -d`, ob der
# Stack wirklich einsatzbereit ist, und misst die Zeit. Ein Schritt besteht nur
# mit genau der erwarteten Antwort (Status und Inhalt); eine Umleitung zaehlt
# nicht als Antwort.
#
#   1. alle Dienste laufen (postgres, api, web, backup), und das Passwort der
#      Einstellungen gilt in der Datenbank
#   2. die API antwortet (/api/health), nennt ihre Version und erreicht
#      ihre Datenbank (/api/ready)
#   3. die Oberflaeche wird ausgeliefert
#   4. ein Administrator kann sich anmelden: Er hat sein Passwort schon selbst
#      gesetzt, oder sein Einmal-Passwort steht im Log
#   5. eine Sicherung laesst sich anlegen ...
#   6. ... und ist wiederherstellbar (verify.sh spielt sie in eine
#      Wegwerf-Datenbank ein und prueft sie; die echte Datenbank bleibt unberuehrt)
#
# Dazu Hinweise, die das Ergebnis nicht aendern: ob die Datenbank noch mit dem
# oeffentlich bekannten Standardpasswort laeuft, ob dieser Rechner das
# Zertifikat der Installation nicht anerkennt (bei einem internen richtig so)
# ob andere Benutzer dieses Rechners die Passwoerter in deploy/.env lesen
# koennen, ob Docker dort einen Wert nur teilweise uebernimmt, und ob die Einstellungen zu einem eigenen Proxy zusammenpassen.
#
# Die Adresse findet der Test selbst: aus SITE_ADDRESS und den veroeffentlichten
# Ports des laufenden Webservers. Er fragt immer diesen Rechner, auch wenn der
# Name der Installation noch nicht im DNS steht.
#
# Nichts davon aendert Daten der Installation -- ausser dass eine zusaetzliche
# Sicherung im Sicherungs-Volume liegt (sie faellt unter die normale
# Aufbewahrung). Ausgabe: je Schritt OK/FEHLER mit Sekunden seit Start,
# Exitcode 0 nur, wenn alles bestanden ist. UEBERSPR. steht vor einem Schritt,
# der auf diese Installation nicht zutrifft, mit dem Grund; er zaehlt nicht als
# Fehler. Auf einer laufenden Installation ist das Schritt 4.
#
# Aufruf (aus dem Verzeichnis, in das ProcWorks geklont wurde):
#   sh deploy/selftest.sh
# Unter Windows in WSL oder Git Bash. Optionen per Umgebung:
#   PROCWORKS_URL   Basis-URL der Oberflaeche, wenn genau diese geprueft werden
#                   soll, z. B. die eines eigenen Proxys (Standard: selbst ermittelt)
#   COMPOSE_FILE    Compose-Datei (Standard deploy/docker-compose.full.yml)
#   WAIT_SECONDS    wie lange auf die API gewartet wird (Standard 300)
#
# Muss POSIX-sh bleiben (wie deploy/backup/*.sh) -- kein bash vorausgesetzt.

set -u

COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.full.yml}"
WAIT_SECONDS="${WAIT_SECONDS:-300}"
START=$(date +%s)
FAILED=0

elapsed() { echo $(( $(date +%s) - START )); }
ok()   { printf '  [OK]     %4ss  %s\n' "$(elapsed)" "$1"; }
fail() { printf '  [FEHLER] %4ss  %s\n' "$(elapsed)" "$1"; FAILED=1; }
# hint TEXT: eine Empfehlung -- zaehlt nicht als Fehler, der Exitcode bleibt.
hint() { printf '  [HINWEIS] %3ss  %s\n' "$(elapsed)" "$1"; }
# skip GRUND: der Schritt trifft auf diese Installation nicht zu -- kein Fehler,
# aber auch kein bestandener Schritt; am Ende steht, wie viele es waren.
SKIPPED=0
skip() { printf '  [UEBERSPR.] %1ss  %s\n' "$(elapsed)" "$1"; SKIPPED=$((SKIPPED + 1)); }
dc()   { docker compose -f "$COMPOSE_FILE" "$@"; }

command -v docker >/dev/null 2>&1 || { echo "docker nicht gefunden"; exit 2; }
command -v curl >/dev/null 2>&1 || { echo "curl nicht gefunden"; exit 2; }
[ -f "$COMPOSE_FILE" ] || { echo "$COMPOSE_FILE fehlt -- aus dem ProcWorks-Verzeichnis aufrufen"; exit 2; }

# find_address -> setzt URL und RESOLVE.
#   URL      die Adresse, unter der ein Nutzer die Oberflaeche aufruft: Schema und
#            Name aus SITE_ADDRESS des Webservers (nur die erste von mehreren),
#            der Port aus der Veroeffentlichung des Containers.
#   RESOLVE  "Name:Port:Adresse" fuer curl: der Name fuehrt auf diesen Rechner.
# Mit PROCWORKS_URL gilt genau diese Adresse, RESOLVE bleibt leer. Laeuft der
# Webserver nicht, bleiben die Standardwerte (die Schritte unten scheitern dann).
find_address() {
    RESOLVE=""
    if [ -n "${PROCWORKS_URL:-}" ]; then URL="${PROCWORKS_URL%/}"; return 0; fi
    _site=$(dc exec -T web printenv SITE_ADDRESS 2>/dev/null | tr -d '\r' | tr ',' ' ')
    _site=${_site# }; _site=${_site%% *}
    case "$_site" in
        http://*)  _scheme=http;  _site=${_site#http://} ;;
        https://*) _scheme=https; _site=${_site#https://} ;;
        *:80|"")   _scheme=http ;;
        *)         _scheme=https ;;
    esac
    _host=${_site%%/*}
    _inner=443; if [ "$_scheme" = http ]; then _inner=80; fi
    case "$_host" in
        *:*) _inner=${_host##*:}; _host=${_host%:*} ;;
    esac
    _host=${_host:-localhost}
    # "0.0.0.0:8080" oder "127.0.0.1:80": Adresse und Port auf diesem Rechner
    _bound=$(dc port web "$_inner" 2>/dev/null | tr -d '\r' | head -n 1)
    _port=${_bound##*:}; _port=${_port:-$_inner}
    _ip=${_bound%:*}
    case "$_ip" in ""|0.0.0.0|"[::]"|::) _ip=127.0.0.1 ;; esac
    RESOLVE="$_host:$_port:$_ip"
    case "$_scheme:$_port" in
        http:80|https:443) URL="$_scheme://$_host" ;;
        *) URL="$_scheme://$_host:$_port" ;;
    esac
}

# shown ADRESSE -> dieselbe Adresse, wie sie ausgegeben werden darf: ohne
# Zugangsdaten (alles vor dem letzten "@", auch wenn ein Passwort unkodierte
# Zeichen wie / ? # enthaelt) und ohne Abfrage und Anker.
shown() {
    _sh="${1##*@}"
    if [ "$_sh" != "$1" ]; then
        case "$1" in http://*) _sh="http://$_sh" ;; https://*) _sh="https://$_sh" ;; esac
    fi
    _sh="${_sh%%\?*}"
    printf '%s' "${_sh%%\#*}"
}

# curl_reason ANTWORT EXITCODE -> warum curl keine Antwort bekam. Im Wortlaut
# von curl nur, wenn die Adresse ganz angezeigt werden darf: Sonst kann der Text
# einen Teil des Passworts nennen, den curl fuer Name oder Port gehalten hat.
curl_reason() {
    if [ "$URL" = "$SHOWN" ]; then
        printf '%s\n' "$1" | sed -n 's/^curl: ([0-9]*) //p' | head -n 1
        return
    fi
    case "$2" in
        3)  echo "Adresse ungueltig -- im Passwort / ? # @ als %2F %3F %23 %40 schreiben" ;;
        6)  echo "Name nicht gefunden" ;;
        7)  echo "keine Verbindung" ;;
        28) echo "Zeit abgelaufen" ;;
        60) echo "Pruefung des Zertifikats fehlgeschlagen" ;;
        *)  echo "curl-Fehler $2" ;;
    esac
}

# get PFAD SEKUNDEN -> fragt URL+PFAD ab, ohne einer Umleitung zu folgen. Setzt
#   STATUS  HTTP-Status, 000 ohne Antwort
#   BODY    Inhalt der Antwort (hoechstens die ersten 64 KB)
#   REASON  was statt der erwarteten Antwort kam, fuer die Fehlermeldung
# Erkennt curl das Zertifikat nicht an, wird ohne diese Pruefung weitergefragt
# und der Grund einmal in UNTRUSTED festgehalten.
INSECURE=""
UNTRUSTED=""
get() {
    # An einem Proxy des Rechners vorbei: gefragt ist dieser Rechner selbst.
    if [ -n "$RESOLVE" ]; then set -- "$1" "$2" --resolve "$RESOLVE" --noproxy '*'; fi
    _path="$1"; _limit="$2"; shift 2
    # shellcheck disable=SC2086  # INSECURE ist leer oder genau ein Schalter
    _answer=$(curl -sS -m "$_limit" $INSECURE "$@" -w '\n%{http_code} %{redirect_url}' "$URL$_path" 2>&1)
    _rc=$?
    if [ "$_rc" -eq 60 ] && [ -z "$INSECURE" ]; then
        UNTRUSTED=$(curl_reason "$_answer" "$_rc")
        INSECURE="-k"
        get "$_path" "$_limit"
        return
    fi
    _last=$(printf '%s\n' "$_answer" | grep '^[0-9][0-9][0-9] ' | tail -n 1)
    STATUS=${_last%% *}
    BODY=$(printf '%s\n' "$_answer" | sed '$d' | head -c 65536)
    case "$STATUS" in
        000) REASON="keine Antwort: $(curl_reason "$_answer" "$_rc")" ;;
        3??) REASON="Status $STATUS, Umleitung nach $(shown "${_last#* }")" ;;
        *)   REASON="Status $STATUS" ;;
    esac
}

# says SCHLUESSEL WERT -> wahr, wenn BODY das JSON-Feld mit diesem Wert enthaelt.
says() { printf '%s' "$BODY" | tr -d ' ' | grep -q "\"$1\":\"$2\""; }

find_address
SHOWN=$(shown "$URL"); SHOWN="${SHOWN%/}"  # ausgegeben wird nur diese Form, nie $URL
echo "ProcWorks-Selbsttest gegen $SHOWN ($(date '+%Y-%m-%d %H:%M:%S'))"

# 1. Dienste
running=$(dc ps --status running --services 2>/dev/null | sort | tr '\n' ' ')
missing=""
for svc in postgres api web backup; do
    case " $running " in *" $svc "*) ;; *) missing="$missing $svc" ;; esac
done
if [ -z "$missing" ]; then ok "Dienste laufen: $running"; else fail "nicht laufend:$missing"; fi

# Passwort der Datenbank. Entschieden wird durch Anmelden, nicht durch Lesen der
# Einstellungen: Eine bestehende Datenbank behaelt ihr Passwort, wenn nur
# deploy/.env geaendert wird -- und umgekehrt. Gefragt wird aus dem
# Sicherungs-Container, denn im Datenbank-Container selbst gilt jede Anmeldung.
# Ausgegeben wird nie ein Passwort. Antwortet die Datenbank gar nicht, entfaellt
# die Pruefung (die uebrigen Schritte melden den Ausfall).
# shellcheck disable=SC2016  # alles wird im Container ausgewertet
password=$(dc exec -T backup sh -c '
    export PGCONNECT_TIMEOUT=5
    pg_isready -q -t 5 || exit 1
    accepts() { PGPASSWORD="$1" psql -w -tA -c "SELECT 1" >/dev/null 2>&1; }
    if accepts process; then echo "standard:$([ "$PGPASSWORD" = process ] && echo same || echo other)"
    elif accepts "$PGPASSWORD"; then echo own
    else echo "rejected:$([ "$PGPASSWORD" = process ] && echo same || echo other)"; fi
' 2>/dev/null | tr -d '\r')
GUIDE="Anleitung: Datenbank-Passwort aendern"
case "$password" in
    standard:same)
        hint "Datenbank laeuft mit dem Standardpasswort -- eigenes setzen (PROCWORKS_DB_PASSWORD in deploy/.env, $GUIDE)" ;;
    standard:other)
        fail "deploy/.env nennt ein eigenes Datenbank-Passwort, in der Datenbank gilt noch das Standardpasswort -- zuerst dort aendern ($GUIDE)" ;;
    rejected:same)
        fail "deploy/.env nennt kein eigenes Datenbank-Passwort, in der Datenbank gilt aber eines -- es gehoert als PROCWORKS_DB_PASSWORD in deploy/.env ($GUIDE)" ;;
    rejected:other)
        fail "das Datenbank-Passwort aus deploy/.env gilt in der Datenbank nicht: sie behaelt das Passwort ihres ersten Starts, bis es dort geaendert wird ($GUIDE)" ;;
esac

# settings_readable_by_all -> wahr, wenn deploy/.env fuer jeden Benutzer dieses
# Rechners lesbar ist. Unter Windows sagen die Unix-Rechte nichts aus (Git Bash
# und WSL zeigen fuer Dateien auf C: feste Werte); dort gilt die Anleitung.
ENV_FILE="$(dirname "$COMPOSE_FILE")/.env"
settings_readable_by_all() {
    [ -f "$ENV_FILE" ] || return 1
    case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) return 1 ;; esac
    case "$(uname -r)" in *[Mm]icrosoft*) case "$(pwd -P)" in /mnt/*) return 1 ;; esac ;; esac
    # shellcheck disable=SC2012  # nur die Rechte (Spalte 1) einer bekannten Datei
    case "$(ls -ldL "$ENV_FILE")" in ???????r*) return 0 ;; esac
    return 1
}
if settings_readable_by_all; then
    hint "$ENV_FILE enthaelt Passwoerter und ist fuer alle Benutzer dieses Rechners lesbar -- einschraenken mit: chmod 600 $ENV_FILE"
fi

# shortened_values -> "NAME (Zeile n), ..." fuer jeden Wert in deploy/.env, den
# Docker nicht so uebernimmt, wie er dasteht: Ausserhalb einfacher
# Anfuehrungszeichen ersetzt es $NAME und ${NAME} (meist durch nichts), macht
# aus $$ ein $ und beendet einen Wert ohne Anfuehrungszeichen vor " #". Das
# Letzte zaehlt nur bei Passwoertern, sonst ist es ein ueblicher Kommentar.
# Ausgegeben wird nie ein Wert: Steht vor dem "=" etwas anderes als ein Name
# (Schreibweise "NAME: wert", Folgezeile eines Werts), nur die Zeilennummer.
shortened_values() {
    [ -f "$ENV_FILE" ] || return 0
    awk -v quote="'" '
        /^[ \t]*#/ || !/=/ { next }
        {
            name = $0; sub(/=.*/, "", name); sub(/^[ \t]*(export[ \t]+)?/, "", name)
            sub(/[ \t]+$/, "", name)
            value = $0; sub(/^[^=]*=[ \t]*/, "", value)
            if (substr(value, 1, 1) == quote) next
            cut = value ~ /[$][A-Za-z_{$]/
            if (name ~ /PASS|SECRET|TOKEN|KEY/ && value !~ /^"/ && value ~ /[ \t]#/) cut = 1
            if (cut && name ~ /^[A-Z][A-Z0-9_]*$/) printf "%s%s (Zeile %d)", between, name, NR
            else if (cut) printf "%sZeile %d", between, NR
            if (cut) between = ", "
        }' "$ENV_FILE"
}
shortened=$(shortened_values)
if [ -n "$shortened" ]; then
    hint "$ENV_FILE: Docker uebernimmt diesen Wert nicht so, wie er dasteht: $shortened -- gehoeren \$ oder # dazu, den ganzen Wert in einfache Anfuehrungszeichen setzen; gilt er schon verkuerzt, erst das Passwort selbst aendern"
fi

# Eigener Proxy davor: Zaehlen Rechner im internen Netz selbst als Proxy, koennen
# sie ihre Absenderadresse frei angeben; nennt nur der Server den Proxy, kommen
# alle Nutzer unter dessen Adresse an. Beides betrifft die Anmeldesperre.
web_trusts=$(dc exec -T web printenv CADDY_TRUSTED_PROXIES 2>/dev/null | tr -d '\r')
api_trusts=$(dc exec -T api printenv PROCWORKS_TRUSTED_PROXIES 2>/dev/null | tr -d '\r')
case "${web_trusts:+web}:${api_trusts:-$web_trusts}" in
    web:*private*)
        hint "eigener Proxy: jede interne Adresse zaehlt als Proxy (private/private_ranges) -- statt dessen die Adresse des Proxys in CADDY_TRUSTED_PROXIES nennen und PROCWORKS_TRUSTED_PROXIES leer lassen" ;;
    web:*|:private|:none|:) ;;
    *)  hint "PROCWORKS_TRUSTED_PROXIES ist gesetzt, CADDY_TRUSTED_PROXIES nicht -- steht ein eigener Proxy davor, gehoert seine Adresse in CADDY_TRUSTED_PROXIES (das genuegt)" ;;
esac

# 2. API (wartet, weil die API beim Start die Datenbank migriert). Gewartet wird
# nur, solange nichts antwortet oder der Webserver die API nicht erreicht.
deadline=$(( $(date +%s) + WAIT_SECONDS ))
while :; do
    get /api/health 5
    case "$STATUS" in 000|502|503|504) ;; *) break ;; esac
    [ "$(date +%s)" -lt "$deadline" ] || break
    sleep 3
done
if [ -n "$UNTRUSTED" ]; then
    hint "HTTPS: dieser Rechner erkennt das Zertifikat nicht an ($UNTRUSTED). Bei einem internen Zertifikat ist das normal; Browser warnen, solange sie dessen Zertifizierungsstelle nicht kennen"
fi
if [ "$STATUS" = 200 ] && says status ok; then
    ok "API antwortet: $BODY"
else
    fail "API antwortet nicht wie erwartet unter $SHOWN/api/health ($REASON)"
fi
get /api/ready 15
if [ "$STATUS" = 200 ] && says status ready; then
    ok "API erreicht ihre Datenbank (/api/ready)"
else
    fail "API erreicht ihre Datenbank nicht ($SHOWN/api/ready: $REASON)"
fi

# 3. Oberflaeche
get / 10
if [ "$STATUS" = 200 ] && printf '%s' "$BODY" | grep -q "<title>ProcWorks"; then
    ok "Oberflaeche wird ausgeliefert"
else
    fail "Oberflaeche wird unter $SHOWN/ nicht ausgeliefert ($REASON)"
fi

# 4. Kann sich ein Administrator anmelden?
# Entschieden wird nach dem, was die Datenbank sagt, nicht danach, ob im Log
# etwas fehlt: Ein fehlendes Einmal-Passwort ist nach dem ersten Wechsel richtig
# und auf einer frischen Installation ein Fehler.

# admin_logins -> gibt "GESAMT EIGENES" aus: Zahl der Administrator-Logins und
# davon derer, die ihr Passwort schon selbst gesetzt haben. Leer, wenn die
# Abfrage scheitert. Gelesen werden nur diese beiden Zahlen.
admin_logins() {
    # shellcheck disable=SC2016  # $POSTGRES_USER wird im Container ausgewertet
    dc exec -T postgres sh -c 'PGCONNECT_TIMEOUT=10 psql -U "$POSTGRES_USER" -d procworks -tA -F " " -c "$1"' sh \
        "SELECT count(*), count(*) FILTER (WHERE NOT must_change) FROM auth_user WHERE CAST(roles AS text) LIKE '%\"admin\"%'" \
        2>/dev/null | tr -d '\r'
}

# Anmeldeverfahren, wie der Server es sieht; leer, wenn er nicht laeuft.
# shellcheck disable=SC2016  # wird im Container ausgewertet
auth_mode=$(dc exec -T api sh -c 'printf %s "${PROCWORKS_AUTH:-open}"' 2>/dev/null | tr -d ' ' | tr 'A-Z' 'a-z')
logins=$(admin_logins)
admins=${logins%% *}
settled=${logins##* }
if [ -n "$auth_mode" ] && [ "$auth_mode" != "password" ]; then
    skip "Einmal-Passwort: entfaellt beim Anmeldeverfahren \"$auth_mode\" (PROCWORKS_AUTH)"
elif [ -z "$logins" ]; then
    fail "Administrator-Logins nicht lesbar (Datenbank nicht bereit?)"
elif [ "$admins" -eq 0 ]; then
    fail "kein Administrator-Login vorhanden (Meldungen: docker compose ... logs api)"
elif [ "$settled" -gt 0 ]; then
    skip "Einmal-Passwort: ein Administrator hat sein Passwort bereits selbst gesetzt"
elif dc logs api 2>/dev/null | grep -q "Initial admin"; then
    ok "Einmal-Passwort des Administrators steht im API-Log (docker compose ... logs api)"
# shellcheck disable=SC2016  # wird im Container ausgewertet
elif dc exec -T api sh -c '[ -n "${PROCWORKS_ADMIN_LOGIN:-}" ] && [ -n "${PROCWORKS_ADMIN_PASSWORD:-}" ]' >/dev/null 2>&1; then
    skip "Einmal-Passwort: das erste Passwort ist in deploy/.env vorgegeben (PROCWORKS_ADMIN_PASSWORD)"
else
    fail "Einmal-Passwort des Administrators steht nicht (mehr) im API-Log, und noch kein Administrator hat ein eigenes"
fi

# 5./6. Sicherung anlegen und pruefen
if made=$(dc exec -T backup sh /opt/backup/backup-once.sh on-demand 2>&1); then
    ok "Sicherung angelegt"
    if dc exec -T backup sh /opt/backup/verify.sh --latest >/dev/null 2>&1; then
        ok "Sicherung ist wiederherstellbar (Probe-Wiederherstellung in Wegwerf-Datenbank)"
    else
        fail "Sicherung liess sich nicht pruefen (docker compose ... exec backup sh /opt/backup/verify.sh --latest)"
    fi
else
    # der Grund steht in der Fehlerzeile des Skripts: ... level=error ... msg="..."
    made=$(printf '%s\n' "$made" | sed -n 's/.*level=error.* msg="\(.*\)".*/\1/p' | tail -n 1)
    fail "Sicherung konnte nicht angelegt werden${made:+: $made}"
fi

echo
if [ "$FAILED" -eq 0 ]; then
    if [ "$SKIPPED" -gt 0 ]; then
        echo "Ergebnis: bestanden in $(elapsed) s ($SKIPPED Schritt uebersprungen, Grund oben)."
    else
        echo "Ergebnis: bestanden in $(elapsed) s."
    fi
    exit 0
fi
echo "Ergebnis: NICHT bestanden (Details oben)."
exit 1
