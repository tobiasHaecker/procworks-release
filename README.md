<!-- SPDX-License-Identifier: BUSL-1.1 -->
# ProcWorks · Correctness by Construction

**Freigaben und Änderungsanträge, die nicht mehr in E-Mail-Ketten und
Excel-Listen hängen bleiben.** ProcWorks bildet solche Abläufe als Prozess ab,
legt jeden Schritt der zuständigen Person vor und zeigt jederzeit, wo ein
Vorgang steht – und lässt dabei nur Prozessmodelle zu, die auch wirklich zu
Ende laufen können.

![ProcWorks im Modellieren: ein Beschaffungsantrag mit zwei parallelen Schritten, den Daten und der Zuständigkeit an jedem Schritt](assets/readme/procworks-modellieren.png)

- **Nur gültige Prozesse:** Jede Änderung am Modell wird vor dem Speichern
  geprüft. Eine Änderung, die den Ablauf hängen ließe oder Daten ohne Quelle
  lesen würde, wird abgelehnt; freigegeben wird nur ein fehlerfreies Modell.
- **Aufgaben an die Richtigen:** Zuständigkeit nach Rolle und Abteilung,
  Vier-Augen-Prinzip, Vertretung bei Abwesenheit.
- **Fristen im Blick:** Fälligkeiten je Schritt, Eskalation bei Überschreitung.
- **Nachvollziehbar:** Jeder Schritt landet in einem Protokoll, dessen
  Hash-Kette nachträgliche Änderungen erkennbar macht.
- **Anbindbar:** BPMN-2.0-Import und -Export, REST-API, Webhooks.
- **Auf Ihrem Server:** In 15 Minuten per Docker eingerichtet; Ihre
  Prozessdaten bleiben auf Ihrem eigenen Server.

> Self-hosted Werkzeug zur **stabilen Prozessmodellierung**,
> **Instanzerstellung/-ausführung** und **intuitiven, modernen Bedienung** –
> auf Basis der Forschungsidee *Correctness by Construction* (ADEPT2,
> Universität Ulm).

[![License: BUSL-1.1](https://img.shields.io/badge/License-BUSL--1.1-blue.svg)](LICENSE)

Dies ist das **Auslieferungs-Repository** von ProcWorks: die Codebasis
(Backend-Kern + Web-Client), Lizenz und die Anleitung zur Inbetriebnahme.
Entwicklung, Konzeptdokumente und Historie liegen in einem separaten,
internen Repository.

---

## Schnellstart: In 15 Minuten einsatzbereit

> ⚠️ **Haftungsausschluss – bitte vor der Inbetriebnahme lesen.** ProcWorks wird
> **„wie besehen", ohne jede Gewährleistung und ohne jede Haftung**
> bereitgestellt. Inbetriebnahme und Nutzung erfolgen **ausschließlich auf
> eigenes Risiko**. Prüfen Sie das Werkzeug zuerst in einer **isolierten
> Testumgebung** und legen Sie **Backups** an. Vollständiger Text:
> [DISCLAIMER.md](DISCLAIMER.md).

> Für mittelständische Unternehmen **ohne eigene IT-Abteilung**. Sie brauchen
> kein Vorwissen – nur einen Rechner mit Internet. ProcWorks startet als ein
> einziger, in sich geschlossener Container-Verbund (Datenbank + Server +
> Oberfläche); Sie installieren **eine** Voraussetzung und führen **einen**
> Befehl aus.

### Standardfall: Windows Server (nichts vorinstalliert)

Auf einem frischen Windows Server sind genau **drei kostenlose Programme** nötig.
Jedes wird per Mausklick installiert – die ausführliche, bebilderte
Schritt-für-Schritt-Anleitung steht in
[docs/Windows-Server-Setup.md](docs/Windows-Server-Setup.md).

1. **WSL2 aktivieren** – einmalig in der PowerShell (als Administrator):
   `wsl --install`, danach den Server neu starten.
2. **Docker Desktop** installieren – von <https://www.docker.com/products/docker-desktop/>,
   bei der Installation „Use WSL 2" aktiviert lassen und einmal starten, bis
   „Engine running" erscheint.
3. **Git** installieren – von <https://git-scm.com/download/win> (Standardoptionen
   genügen).

Danach in der PowerShell **diese Zeilen** ausführen (holt ProcWorks, vergibt
ein eigenes Datenbank-Passwort und startet alles):

```powershell
cd C:\
git clone https://github.com/tobiasHaecker/procworks-release.git ProcWorks
cd C:\ProcWorks
$b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
"PROCWORKS_DB_PASSWORD=$(-join ($b | ForEach-Object { $_.ToString('x2') }))" | Add-Content -Encoding ascii deploy\.env
docker compose -f deploy/docker-compose.full.yml up -d
```

Fertig. Im Browser `http://localhost` öffnen – es erscheint das Login-Fenster.

> ⚠️ **So gestartet ist ProcWorks nur für den Test am eigenen Rechner
> gedacht.** Die Verbindung ist **unverschlüsselt** (HTTP): Greifen andere
> Rechner zu, gehen Passwörter und Anmeldungen lesbar über das Netz. Bevor
> Kolleginnen und Kollegen damit arbeiten, schalten Sie
> [HTTPS ein](#https-einschalten) – zwei Zeilen in `deploy\.env`.

Die beiden mittleren Zeilen legen die Datei `deploy\.env` mit einem zufälligen
Datenbank-Passwort an – einmalig, vor dem ersten Start. **In dieser Datei
stehen alle Einstellungen Ihrer Installation**; die Compose-Datei selbst
ändern Sie nie – siehe
[Einstellungen](#einstellungen-e-mail-und-anbindungen-deployenv). Bewahren Sie
eine Kopie von `deploy\.env` getrennt und sicher auf. Haben auf dem Rechner noch
andere ein Konto, beschränken Sie den Zugriff auf die Datei – der Befehl steht
in der [Windows-Anleitung](docs/Windows-Server-Setup.md), Abschnitt 5.1.

Der Stack lädt dabei die fertigen Images der Version dieses Checkouts von
`ghcr.io` herunter; nur das kleine Image der Datensicherung entsteht auf Ihrem
Rechner. Was an den Images geprüft wird, steht unter
[Versionen und Updates](#versionen-und-updates). Wer den Quelltext selbst
ändert, startet mit `up --build -d` und baut aus dem Checkout.

#### Erste Anmeldung als Administrator

- **Login:** `admin`
- **Passwort:** ein **einmaliges Start-Passwort**, das beim allerersten Start
  automatisch erzeugt und **ins Server-Log geschrieben** wird. Beim ersten
  Anmelden verlangt das System sofort ein eigenes, neues Passwort.

So lesen Sie das Start-Passwort aus dem Server-Log – in der **PowerShell**, aus
dem Ordner `C:\ProcWorks`:

```powershell
docker compose -f deploy/docker-compose.full.yml logs api | Select-String "Initial admin"
```

Die gesuchte Zeile sieht so aus (das Passwort steht hinter `temporary password=`):

```text
Initial admin account created (login='admin', temporary password='…').
```


### macOS / Linux (zum Ausprobieren)

Voraussetzung ist nur **Docker** (Docker Desktop auf macOS, Docker Engine unter
Linux). Auf dem Mac nach der Installation Docker Desktop einmal starten und dann
ein **neues Terminalfenster** öffnen – erst dort findet die Kommandozeile den
Befehl `docker`. Dann:

```bash
git clone https://github.com/tobiasHaecker/procworks-release.git procworks
cd procworks
# deploy/.env hält alle Einstellungen der Installation, auch Passwörter: nur für
# Sie lesbar anlegen, dann ein eigenes Datenbank-Passwort eintragen
touch deploy/.env && chmod 600 deploy/.env
echo "PROCWORKS_DB_PASSWORD=$(openssl rand -hex 24)" >> deploy/.env
docker compose -f deploy/docker-compose.full.yml up -d
# Oberfläche: http://localhost   ·   Login: admin
# Unverschlüsselt -- nur für den Test am eigenen Rechner; vor dem Einsatz im
# Netz HTTPS einschalten (Abschnitt "HTTPS einschalten" unten).
# Das einmalige Start-Passwort steht im Server-Log (hinter "temporary password="):
docker compose -f deploy/docker-compose.full.yml logs api | grep "Initial admin"
```

### Ist alles bereit? Der Selbsttest

Nach dem Start prüft **ein Befehl**, ob die Installation wirklich einsatzbereit
ist – mit Zeitangabe je Schritt: Dienste laufen, Server und Oberfläche antworten,
das Start-Passwort liegt vor, eine Sicherung lässt sich anlegen **und** wieder
einspielen (geprüft in einer Wegwerf-Datenbank, Ihre Daten bleiben unberührt).

```bash
sh deploy/selftest.sh
```

Unter Windows in **WSL** oder **Git Bash** aus dem Ordner `C:\ProcWorks`
ausführen. Am Ende steht „Ergebnis: bestanden" oder, was genau fehlt.

Die Adresse findet der Selbsttest selbst – auch mit eigenem Namen, HTTPS oder
anderen Ports; er fragt immer den Rechner, auf dem er läuft. Eine Zeile mit
**`[HINWEIS]`** ist kein Fehler, sondern eine Empfehlung, etwa solange die
Datenbank das mitgelieferte Standardpasswort hat, der Rechner ein selbst
ausgestelltes Zertifikat nicht kennt oder ein Passwort in `deploy/.env` wegen
seiner Sonderzeichen nur teilweise ankommt. Wie Sie stattdessen eine andere Adresse
prüfen, etwa die eines eigenen Proxys, steht am Anfang der Datei
`deploy/selftest.sh`.

Der Selbsttest eignet sich auch später, etwa nach einem Update. Hat der
Administrator sein Start-Passwort schon geändert, wird dieser Schritt
**übersprungen** und mit dem Grund genannt; das Ergebnis bleibt „bestanden".

### Sofort ausprobieren: Beispieldaten laden

Damit alle Funktionen **sofort greifbar** sind, bringt ProcWorks fertige
Beispieldaten mit (eine Organisation „Acme", zwei Prozesse und drei Vorgänge –
zwei laufend, einer abgeschlossen). So laden Sie sie:

1. Als **Administrator** anmelden.
2. In die Sicht **Administration** wechseln und zum Bereich **„Wartung"**
   scrollen.
3. **„Beispieldaten laden"** klicken und bestätigen.

Daneben steht **„Order-to-Cash-Beispiel laden"** — ein deutlich umfangreicherer
Datensatz, der einen kompletten Geschäftsprozess vom Angebot über Lieferung und
Rechnung bis ins Mahnwesen abbildet (sechs Prozesse, eine eigene Beispielfirma,
neun vorbereitete Vorgänge). Er eignet sich, wenn Sie sehen möchten, wie ein
echter Ablauf mit mehreren Abteilungen aussieht; für den ersten Eindruck sind die
normalen Beispieldaten die schnellere Wahl.

Derselbe Bereich enthält **„Auf Null zurücksetzen"**, um jederzeit wieder mit
einem leeren System zu starten. Alles davon ist **nur für Administratoren**
sichtbar.

Beim **allerersten Start** geht es auch ohne Anmeldung und ohne Klicks: Stellen
Sie dem Startbefehl die beiden Schalter voran, dann sind die Beispieldaten schon
da, sobald die Oberfläche erscheint.

```bash
PROCWORKS_LOAD_DEMO=1 PROCWORKS_LOAD_O2C=1 \
  docker compose -f deploy/docker-compose.full.yml up -d
```

In der PowerShell entspricht das `$env:PROCWORKS_LOAD_DEMO="1"` (und dasselbe für
`PROCWORKS_LOAD_O2C`) **vor** dem `docker compose`-Aufruf. Die Schalter greifen
**nur, solange noch kein Prozess gespeichert ist** – eine laufende Installation
bleibt unberührt, ein zweiter Start ändert nichts.

Nach dem Laden können Sie sich mit den **Testbenutzern** anmelden. Ihr
gemeinsames Passwort wird bei jedem Laden **neu und zufällig** vergeben – ein
fest vorgegebenes Passwort wäre auf Ihrem Server eine offene Tür. Nach
„Beispieldaten laden“ zeigt die Oberfläche es **einmal** an; beim Laden über die
Startschalter steht es im Server-Log:

```bash
docker compose -f deploy/docker-compose.full.yml logs api | grep "Example accounts"
```


| Login | Person | Rolle | Sieht / kann |
| --- | --- | --- | --- |
| `mara.modell` | Mara Modell | Modellierer | Prozesse modellieren, Daten/Organisation pflegen |
| `erika.sander` | Erika Sander | Bearbeiter | Aufgaben erledigen (hat offene Urlaubsanträge) |
| `tom.berger` | Tom Berger | Bearbeiter (Leitung) | Genehmigungen erteilen |
| `paul.klein` | Paul Klein | Bearbeiter (Einkauf) | Angebote einholen (Beschaffungsantrag) |
| `sabine.chef` | Sabine Chef | Bearbeiter (Geschäftsleitung) | Toms Urlaubsantrag genehmigen (Vorgesetzte der Leitung) |
| `vera.viewer` | Vera Viewer | Leser | Monitoring, Auswertungen und Audit-Protokoll **aller** Vorgänge ansehen, nichts ändern (Aufsichtsrolle, siehe [Windows-Anleitung](docs/Windows-Server-Setup.md), „Was eine Rolle sieht“) |

> Die Testbenutzer existieren erst **nach** dem Laden der Beispieldaten und nur
> im Login-Betrieb (Standard im mitgelieferten Stack). Bitte vor dem
> Produktivbetrieb über **„Auf Null zurücksetzen"** entfernen.

### HTTPS einschalten

Im Auslieferungszustand antwortet ProcWorks auf Port 80 **unverschlüsselt** –
gedacht für den Test am eigenen Rechner. Für den Betrieb im Netz braucht der
Server einen Domainnamen, der auf ihn zeigt (DNS-Eintrag), und die Ports 80
und 443 müssen aus dem Internet erreichbar sein. Dann in `deploy/.env`:

```ini
SITE_ADDRESS=prozesse.ihre-firma.de
ACME_EMAIL=it@ihre-firma.de
```

und den Stack neu erzeugen:

```bash
docker compose -f deploy/docker-compose.full.yml up -d
```

Der mitgelieferte Webserver holt und erneuert das Zertifikat selbst (Let's
Encrypt), leitet Aufrufe über `http://` auf `https://` um und weist Browser
an, die Adresse künftig nur noch verschlüsselt aufzurufen. Die Oberfläche
steht danach unter `https://prozesse.ihre-firma.de`.

Lauscht ProcWorks auf einem anderen HTTPS-Port (`PROCWORKS_HTTPS_PORT=8443`),
gehört der Port zur Adresse: `https://prozesse.ihre-firma.de:8443`. Geben Sie
genau diese weiter – Aufrufe über `http://` leitet der Webserver ohne Portangabe
um, also auf den Standardport 443.

Die Ports 80 und 443 veröffentlicht der Stack auf allen Netzwerkadressen des
Servers – das ist für den Zugriff aus dem Netz und für das Ausstellen des
Zertifikats nötig. Wer ProcWorks **nur intern** betreibt und den Server nicht
aus dem Internet erreichbar machen kann, erhält auf diesem Weg kein
Zertifikat: Dann gehört ein eigener HTTPS-Proxy des Unternehmens davor (siehe
[Windows-Anleitung, „Anmeldesperre und Docker Desktop“](docs/Windows-Server-Setup.md#anmeldesperre-und-docker-desktop)
für die dazugehörige Einstellung `CADDY_TRUSTED_PROXIES`). Läuft dieser
Proxy auf demselben Server, macht `PROCWORKS_HTTP_PORT=127.0.0.1:80` in
`deploy/.env` ProcWorks nur noch über ihn erreichbar.

### Einstellungen: E-Mail und Anbindungen (`deploy/.env`)

**Alle** Einstellungen gehören in die Datei **`deploy/.env`** neben der
Compose-Datei – Docker liest sie beim Start automatisch. Die Compose-Datei
selbst bleibt unverändert: Jedes Update ersetzt sie, und eine dort
eingetragene Einstellung fiele dabei ohne Meldung auf den Standard zurück;
`deploy/.env` gehört nicht zum Repository und bleibt erhalten. Nach einer
Änderung einmal `docker compose -f deploy/docker-compose.full.yml up -d`
ausführen.

Welche Einstellungen es gibt, zeigt die Vorlage
[`deploy/.env.example`](deploy/.env.example) – jede mit Erklärung und
Standardwert: Datenbank-Passwort, Adresse und HTTPS, Anmeldung, E-Mail,
Datensicherung (Verschlüsselung, Kopie außer Haus), Anbindungen. Übernehmen
Sie die benötigte Zeile ohne das führende `# ` nach `deploy/.env`.

**Datenbank-Passwort:** Der Schnellstart oben setzt `PROCWORKS_DB_PASSWORD`
vor dem ersten Start. Fehlt die Zeile, läuft die Datenbank mit einem
öffentlich bekannten Standardpasswort. Auf einer bestehenden Installation
lässt es sich nachträglich ändern – in der richtigen Reihenfolge, siehe
[Windows-Anleitung, „Datenbank-Passwort ändern“](docs/Windows-Server-Setup.md#datenbank-passwort-ändern).

**E-Mail-Benachrichtigungen** (modellierte Mails an Bearbeiter oder
Gruppenpostfächer):

```ini
PROCWORKS_SMTP_HOST=smtp.ihre-firma.de
PROCWORKS_SMTP_PORT=587
PROCWORKS_SMTP_USER=procworks@ihre-firma.de
PROCWORKS_SMTP_PASSWORD=geheim
PROCWORKS_MAIL_FROM=procworks@ihre-firma.de
# PROCWORKS_SMTP_TLS=0   nur für Server ohne STARTTLS
# PROCWORKS_SMTP_EHLO_NAME=procworks.ihre-firma.de   Name in der Begrüßung
# PROCWORKS_SMTP_CA_FILE=/certs/firmen-ca.pem   eigene Zertifikatsstelle
```

**Das Zertifikat des Mailservers wird geprüft.** `PROCWORKS_SMTP_HOST` muss
der Name sein, auf den das Zertifikat ausgestellt ist (keine IP-Adresse).
Stammt das Zertifikat von einer eigenen Zertifikatsstelle Ihres Unternehmens,
legen Sie deren PEM-Datei in den Ordner `deploy/certs/` und nennen sie als
`PROCWORKS_SMTP_CA_FILE=/certs/<Datei>`. Besteht der Mailserver die Prüfung
nicht, wird nichts versendet – weder Zugangsdaten noch Benachrichtigungen;
der Grund steht in der Verwaltung unter „E-Mail-Ausgang“ und im Protokoll der
API. Lässt sich das Zertifikat nicht prüfbar machen, schaltet
`PROCWORKS_SMTP_TLS_INSECURE=1` die Prüfung als Ausnahme ab: Die Verbindung
bleibt verschlüsselt, schützt aber nicht mehr vor einem fremden Server an der
Adresse des Mailservers.

Ohne `PROCWORKS_SMTP_EHLO_NAME` begrüßt ProcWorks den Mailserver mit der
IP-Adresse seiner Verbindung (z. B. `[192.0.2.10]`). **Im Docker-Betrieb ist
das die Adresse des Containers im Docker-Netz** (etwa `[172.18.0.3]`), nicht
die Adresse, unter der der Mailserver Ihren Server sieht. Prüft Ihr
Mailserver die Begrüßung (HELO-Prüfung) oder verlangt er einen Namen, setzen
Sie die Variable: den vollständigen DNS-Namen des ProcWorks-Servers
(mindestens ein Punkt, nur Buchstaben, Ziffern, Bindestriche, der letzte Teil
nicht nur aus Ziffern) oder ein Adressliteral in eckigen Klammern wie
`[192.0.2.10]` bzw. `[IPv6:2001:db8::1]` (ohne Zonenangabe wie `%eth0`). Eine
IP-Adresse ohne Klammern ist kein Name. Ein ungültiger Wert verhindert den
Start mit einer Meldung, die die Variable und den Grund nennt.

`PROCWORKS_MAIL_FROM` muss eine vollständige Adresse sein
(`name@ihre-firma.de` oder `ProcWorks <name@ihre-firma.de>`). Fehlt sie, ist
sie keine einzelne Adresse in gültiger Form (etwa nur `procworks`, doppelte
spitze Klammern oder zwei Adressen) oder fehlt ihr eine vollständige Domain
(etwa `procworks@server`), schreibt die API
beim Start **eine Warnung** mit dem Grund ins Protokoll
(`docker compose -f deploy/docker-compose.full.yml logs api`) und startet
trotzdem; viele Mailserver lehnen solche Mails ab.

Ob es funktioniert, zeigt die Verwaltung im Bereich **„E-Mail-Ausgang"**.
Ohne Mailserver stehen Benachrichtigungen dort als „verworfen – kein
Mailserver“; sie werden auch später nicht nachgeschickt.

**Anbindungen und Worker** (andere Programme, die Aufgaben abholen oder
Vorgänge starten): Sie melden sich nicht mit Passwort an, sondern mit einem
**Maschinen-Token** der Rolle `integration`. Ein langes Zufallswort als Token
wählen und mit den nötigen Rechten eintragen:

```ini
PROCWORKS_TOKENS_JSON={"<langes-zufallswort>": {"subject": "erp-worker", "roles": ["integration"], "scopes": ["tasks:fetch", "tasks:complete"]}}
```

Welche Rechte (`scopes`) es gibt und wie ein Worker arbeitet, beschreibt der
[Integrations-Leitfaden](docs/Integrations-Leitfaden.md). Andere Rollen als
`integration` nimmt ProcWorks für Tokens neben den Passwort-Logins nicht an.

**Mehrere API-Prozesse** brauchen synchron laufende Uhren (NTP auf allen
Rechnern): Reservierungen von Zustellungen vergleicht jeder Prozess mit seiner
eigenen Uhr; geht eine um mehr als eine Minute vor, kann eine laufende
Zustellung ein zweites Mal hinausgehen.

**Datenbankverbindungen** (nur nötig bei mehreren API-Prozessen oder einer
Datenbank mit wenigen Verbindungen): Ein API-Prozess öffnet höchstens
`PROCWORKS_DB_POOL_SIZE` + `PROCWORKS_DB_MAX_OVERFLOW` Verbindungen zur
Datenbank (Standard 10 + 10 = 20). Ist alles belegt, wartet eine Anfrage bis
zu `PROCWORKS_DB_POOL_TIMEOUT` Sekunden (Standard 30) und meldet dann
„vorübergehend nicht verfügbar“ (503). Faustregel: **Anzahl API-Prozesse ×
(Pool + Überlauf) kleiner als `max_connections` von PostgreSQL** (Standard 100),
mit Reserve für Sicherung und Verwaltung. Erlaubt sind einfache Zahlen: Pool
1–100, Überlauf 0–100, Wartezeit 1–300 Sekunden. Ein ungültiger Wert (etwa `0`,
`1_0` oder `1e-9`) verhindert den Start der API, die Meldung steht im Log.
`PROCWORKS_DB_STATEMENT_TIMEOUT` (Sekunden, Standard 30, `0` = ohne Grenze,
höchstens 3600) begrenzt, wie lange ein einzelner Datenbankbefehl der API
dauern darf – etwa beim Warten auf eine Sperre, die eine andere Sitzung hält.
Danach bricht die Datenbank ihn ab, die Anfrage meldet 503 und ändert nichts.
Das gilt auch für Sperren von außerhalb der Anwendung: Hält etwa eine von
Hand geöffnete Datenbanksitzung die Zeile des Ereignisverlaufs (Tabelle
`audit_chain`) gesperrt, beantwortet die API jede ändernde Anfrage, die ein
Ereignis schreibt, nach dieser Zeit mit 503, bis die Sitzung die Sperre
freigibt. Solche Sitzungen daher kurz halten und mit `COMMIT` oder `ROLLBACK`
beenden.
Antwortet die Datenbank gar nicht mehr (eingefrorener Server), gibt die API
eine Anfrage nach diesem Wert plus höchstens 10 Sekunden mit 503 auf; mit `0`
wartet sie unbegrenzt. Sicherung, Wiederherstellung und Datenbank-Updates beim
Start sind davon nicht betroffen.

**Idempotency-Keys** (optional): Die API speichert zu einem Schlüssel nur
einen mit einem Servergeheimnis gebildeten Prüfwert (HMAC) und die Kennung des
angelegten Objekts, keine Antwortdaten. Ohne weitere Einstellung erzeugt das
Datenbank-Update einmalig ein zufälliges Geheimnis in der Datenbank, das alle
API-Prozesse teilen. Wer es außerhalb der Datenbank halten will (dann bestätigt
auch eine Datenbankkopie allein keinen Schlüssel), setzt
`PROCWORKS_IDEMPOTENCY_SECRET` auf mindestens 32 zufällige Zeichen (etwa
`openssl rand -hex 32`) – auf **allen** API-Prozessen gleich. Ein Wechsel lässt
nur die Wiederholungen der letzten 24 Stunden einmal neu ausführen.

```ini
PROCWORKS_DB_POOL_SIZE=10
PROCWORKS_DB_MAX_OVERFLOW=10
```

**Eskalationen** prüft die API im Hintergrund, standardmäßig einmal je Minute
(`PROCWORKS_ESCALATION_SWEEP_SECONDS`, Sekunden von 1 bis 86 400; `0`
schaltet die Prüfung in diesem Prozess ab). Eine fällige Eskalationsstufe feuert damit bis zu einem
Takt nach ihrem Fälligkeitszeitpunkt. Bei mehreren API-Prozessen dürfen alle
prüfen – jede Stufe feuert trotzdem genau einmal.

## Versionen und Updates

**Dieses Repository stellt nur die jeweils aktuelle Version bereit.** Ältere
Versionen sind veraltet und dürfen nicht mehr installiert werden; sie
enthalten Fehler, die in der aktuellen Version behoben sind. Sie bleiben im
Bereich [Releases](https://github.com/tobiasHaecker/procworks-release/releases)
aufgelistet – jeweils mit diesem Hinweis und den behobenen Fehlern, aber ohne
herunterladbaren Code. Welche Version welchen Fehler behoben hat, steht auch
in der [Versionshistorie](docs/Versionshistorie.md); was
die aktuelle Version neu bringt, auf ihrer
[Release-Seite](https://github.com/tobiasHaecker/procworks-release/releases/latest).

**Was an den Images geprüft ist.** Zum Zeitpunkt der Veröffentlichung sind die
Images von ProcWorks auf bekannte Sicherheitslücken der Stufen „hoch“ und
„kritisch“ geprüft. Gibt es für einen Fund eine Korrektur, erscheint die Version
erst, wenn sie enthalten ist oder feststeht, dass ProcWorks den betroffenen Teil
nicht verwendet. Lücken werden aber auch danach bekannt. Deshalb wird die
jeweils aktuelle Version wöchentlich erneut auf Sicherheitslücken geprüft. Eine
Korrektur kommt immer als neue Version, nie nachträglich in eine vorhandene –
Ihre Installation erhält sie erst mit dem Update. Die Datenbank läuft im
offiziellen PostgreSQL-Image von Docker Hub, das wir nicht selbst bauen; ein
neuerer Stand davon kommt mit einer neuen Version, sobald er dort bereitsteht.

**Bitte halten Sie Ihre Installation aktuell.** Das Update (vorher eine
Sicherung anlegen):

```bash
git fetch origin
git reset --hard origin/main
docker compose -f deploy/docker-compose.full.yml pull
docker compose -f deploy/docker-compose.full.yml build backup
docker compose -f deploy/docker-compose.full.yml up -d
```

Weil das Repository keine Historie älterer Versionen enthält, funktioniert
`git pull` nicht; der Weg oben funktioniert von jeder älteren Version aus.
Ihre Einstellungen in `deploy/.env` bleiben erhalten; ein dort gesetztes
`PROCWORKS_VERSION` bitte entfernen, es hielte die alte Version fest.
**Änderungen an der Compose-Datei selbst gehen bei jedem Update verloren.**
Wer dort früher Werte eingetragen hat (Datenbank-Passwort, Domain für HTTPS,
Passphrase der Datensicherung), überträgt sie **vor** dem Update nach
`deploy/.env` – sonst gelten danach wieder die Standardwerte. Details, auch für
Windows: [Windows-Server-Setup](docs/Windows-Server-Setup.md), Abschnitt
„Update auf eine neue Version“.

## Inhalt dieses Repositories

```text
.
- core/                        # Headless Backend-Kern (Python/FastAPI)
- web/                         # Schlanker No-Build-Web-Client (HTML/CSS/JS)
- deploy/                      # Caddyfile, docker-compose.full.yml, Helm-Chart
- assets/readme/               # Bilder dieser README
- docs/Windows-Server-Setup.md # Ausführliche Installations- und Betriebsanleitung
- docs/Betriebs-Backup-Leitfaden.md # Sichern & Wiederherstellen im Betrieb
- docs/PITR-Leitfaden.md        # Optional: Point-in-Time-Recovery (fortgeschritten)
- docs/Versionshistorie.md     # Alle Versionen mit Status und behobenen Fehlern
- LICENSE                      # Business Source License 1.1
- DISCLAIMER.md                # Vollständiger Haftungsausschluss
```

Details zum Backend-Kern (API-Endpunkte, lokale Entwicklung, Tests):
[core/README.md](core/README.md).

## Datensicherung

Der mitgelieferte Stack sichert die Datenbank **automatisch täglich** (eigener
`backup`-Dienst, keine Einrichtung nötig). Wie Sie Sicherungen ansehen, außer
Haus kopieren, verschlüsseln und im Ernstfall zurückspielen, steht im
[Betriebs-Backup-Leitfaden](docs/Betriebs-Backup-Leitfaden.md).

## Lizenz

Veröffentlicht unter der Business Source License 1.1 (BUSL-1.1) –
mit einsehbarem Quellcode (source-available, kein Open Source im Sinne
der OSI; ab dem Change Date Apache-2.0) und kostenlos zum Testen, Entwickeln und für
nicht-konkurrierende Produktivnutzung, ohne jegliche Gewährleistung
oder Haftung. Eine konkurrierende kommerzielle Nutzung (insbesondere
das Anbieten als gehosteter/eingebetteter Dienst im Wettbewerb zum
Lizenzgeber oder der Weiterverkauf als kommerzielles
Prozessmanagement-Produkt) erfordert eine kommerzielle Lizenz des
Lizenzgebers. Siehe [LICENSE](LICENSE). Für kommerzielle Lizenzen wende dich
an den Lizenzgeber.

### Haftungsausschluss

ProcWorks wird **„wie besehen" (as is)**, **ohne jede Gewährleistung** und
**ohne jede Haftung** bereitgestellt. Bezug, Installation, Inbetriebnahme und
Nutzung erfolgen **ausschließlich auf eigenes Risiko und in eigener
Verantwortung**. Vollständiger Text: [DISCLAIMER.md](DISCLAIMER.md).

© 2026 Tobias Häcker – alle Rechte vorbehalten.
