# ProcWorks auf einem Windows Server einrichten (Schritt für Schritt)

Diese Anleitung beschreibt die **Erstinstallation von Grund auf**. Es wird davon
ausgegangen, dass auf dem Server **noch nichts vorbereitet** wurde (kein Docker,
kein Git, kein Quellcode).

ProcWorks läuft als Container-Verbund (PostgreSQL + API + Web/Reverse-Proxy).
Der einfachste Weg auf Windows ist **Docker Desktop mit WSL2** zusammen mit der
mitgelieferten Compose-Datei [`deploy/docker-compose.full.yml`](../deploy/docker-compose.full.yml).

> ⚠️ **Haftungsausschluss – vor der Installation lesen.** ProcWorks wird **„wie
> besehen", ohne jede Gewährleistung und ohne jede Haftung** bereitgestellt.
> Installation, Inbetriebnahme und Betrieb erfolgen **ausschließlich auf eigenes
> Risiko und in eigener Verantwortung**. Im größtmöglichen gesetzlich zulässigen
> Umfang wird **keine Haftung** übernommen – weder für Schäden am Server, an
> Betriebssystem, paralleler oder anderer Software, Netzwerken oder Infrastruktur
> (Inbetriebnahme) noch für Verlust/Beschädigung von Daten oder fehlerhafte
> Geschäftsprozesse (Nutzung). Setzen Sie ProcWorks **nicht** ungeprüft auf einem
> produktiven Server ein: Verwenden Sie eine **isolierte Umgebung** bzw. einen
> dedizierten Server, legen Sie **Backups** an und sichern Sie den Zugang ab. Der
> vollständige Text steht in [DISCLAIMER.md](../DISCLAIMER.md).

> Empfohlen: **Windows Server 2022** (oder neuer) mit Internetzugang und
> Administratorrechten. Mindestens 2 CPU-Kerne, 4 GB RAM, 20 GB freier
> Speicher.

---

## Übersicht der Schritte

1. WSL2 aktivieren
2. Docker Desktop installieren
3. Git installieren
4. Quellcode holen
5. Konfiguration anpassen (`deploy\.env`: Datenbank-Passwort, weitere Einstellungen)
6. Stack starten
7. Funktion prüfen
8. Erstmalig anmelden und weitere Logins anlegen
9. Betrieb: Autostart, Update, Stopp, Backup

---

## 1. WSL2 aktivieren

Die Linux-Container von ProcWorks benötigen WSL2 (Windows-Subsystem für Linux).

1. **PowerShell als Administrator** öffnen (Startmenü → „PowerShell" → Rechtsklick
   → „Als Administrator ausführen").
2. WSL installieren:

   ```powershell
   wsl --install
   ```

3. **Server neu starten**, wenn dazu aufgefordert wird.
4. Nach dem Neustart prüfen, dass WSL2 Standard ist:

   ```powershell
   wsl --set-default-version 2
   wsl --status
   ```

> Falls `wsl --install` meldet, dass die Virtualisierung deaktiviert ist:
> Virtualisierung (Intel VT-x / AMD-V) im BIOS/UEFI bzw. – bei einer VM – in den
> VM-Einstellungen aktivieren („nested virtualization").

---

## 2. Docker Desktop installieren

1. Installer herunterladen: <https://www.docker.com/products/docker-desktop/>
   (Datei `Docker Desktop Installer.exe`).
2. Installer ausführen, dabei die Option **„Use WSL 2 instead of Hyper-V"**
   aktiviert lassen.
3. Nach der Installation **Docker Desktop starten** und einmal abwarten, bis es
   den Status **„Engine running"** anzeigt.
4. Installation in einer neuen PowerShell prüfen:

   ```powershell
   docker version
   docker compose version
   ```

   Beide Befehle müssen eine Versionsnummer ausgeben.

> Hinweis zur Lizenz: Docker Desktop ist für größere Unternehmen
> kostenpflichtig. Alternativ kann Docker Engine direkt in einer WSL2-Ubuntu-
> Distribution installiert werden; die Compose-Befehle bleiben identisch.

---

## 3. Git installieren

1. Git für Windows herunterladen und installieren:
   <https://git-scm.com/download/win> (Standardoptionen genügen).
2. Prüfen:

   ```powershell
   git --version
   ```

---

## 4. Quellcode holen

1. Einen Zielordner wählen, z. B. `C:\ProcWorks`:

   ```powershell
   cd C:\
   git clone https://github.com/tobiasHaecker/procworks-release.git ProcWorks
   cd C:\ProcWorks
   ```

Alle folgenden Befehle werden **aus diesem Ordner** (`C:\ProcWorks`) ausgeführt.

---

## 5. Konfiguration anpassen

Alle Einstellungen stehen in **einer** Datei: `C:\ProcWorks\deploy\.env`. Docker
liest sie beim Start automatisch. Die Compose-Datei
(`deploy\docker-compose.full.yml`) bleibt **unverändert** – jedes Update ersetzt
sie, und eine dort eingetragene Einstellung fiele dabei ohne Meldung auf den
Standard zurück. `deploy\.env` gehört nicht zum Repository und übersteht jedes
Update.

### 5.1 Datenbank-Passwort setzen

**Einmalig, vor dem allerersten Start**, diese beiden Zeilen ausführen. Sie
legen `deploy\.env` an und tragen ein zufälliges Datenbank-Passwort ein:

```powershell
$b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
"PROCWORKS_DB_PASSWORD=$(-join ($b | ForEach-Object { $_.ToString('x2') }))" | Add-Content -Encoding ascii deploy\.env
```

Die Datei erbt die Rechte des Laufwerks `C:\` und ist damit für jedes Konto
dieses Servers lesbar. Den Zugriff auf das eigene Konto, die Administratoren und
das System beschränken:

```powershell
icacls deploy\.env /inheritance:r /grant:r "$(whoami):F" "*S-1-5-32-544:F" "*S-1-5-18:F"
icacls deploy\.env
```

Die zweite Zeile zeigt das Ergebnis: genau diese drei Einträge. Die Rechte
bleiben beim Bearbeiten der Datei erhalten; für eine bestehende Datei gilt
derselbe Befehl. Wer ProcWorks von einem anderen Konto aus startet oder
aktualisiert, führt ihn dort aus oder trägt dieses Konto zusätzlich ein – sonst
kann Docker die Einstellungen nicht lesen.

Das Passwort gilt für Datenbank, Server und Datensicherung zugleich. Ohne
diese Zeile liefe die Datenbank mit einem öffentlich bekannten
Standardpasswort.

> **Nur vor dem ersten Start.** Eine bestehende Datenbank behält ihr Passwort;
> dort gilt [Abschnitt 9, „Datenbank-Passwort ändern“](#datenbank-passwort-ändern).
> Die Zeilen auf einer laufenden Installation zu wiederholen, sperrt den
> Server aus der Datenbank aus.

> **`deploy\.env` enthält Passwörter.** Legen Sie eine Kopie getrennt und sicher
> ab (Passwort-Manager/Tresor): Sie steht nicht in der Datensicherung, und ohne
> das Datenbank-Passwort gelingt keine vollständige Wiederherstellung.

### 5.2 Weitere Einstellungen

Jede weitere Einstellung ist eine Zeile `NAME=Wert` in derselben Datei:

```powershell
notepad deploy\.env
```

Welche es gibt, zeigt die Vorlage `deploy\.env.example` – jede mit Erklärung
und Standardwert. Übernehmen Sie die benötigte Zeile ohne das führende `# `
und tragen Sie Ihren Wert ein. Enthält ein Wert `$`, `#`, Leerzeichen oder
Anführungszeichen, setzen Sie ihn in einfache Anführungszeichen
(`NAME='Wert mit $'`). Beim Speichern den Dateityp „Alle Dateien“ wählen,
damit keine Endung `.txt` angehängt wird.

Eine Anmeldung mit Benutzername und Passwort ist bereits der Standard; dafür
ist nichts einzutragen. Den ersten Administrator legt der Server beim Start
selbst an (Abschnitt 8).

### 5.3 HTTPS einschalten

Ohne weitere Angabe antwortet ProcWorks auf Port 80 **unverschlüsselt**:
Passwörter und Anmeldungen gehen dann lesbar über das Netz. Das ist nur für
den Test am eigenen Rechner gedacht. Für den Betrieb im Netz die beiden Werte
in `deploy\.env` setzen:

```ini
SITE_ADDRESS=prozesse.meine-firma.de
ACME_EMAIL=it@meine-firma.de
```

Voraussetzung: Der DNS-Eintrag der Domain zeigt auf den Server, und die Ports
**80** und **443** sind aus dem Internet erreichbar. Der mitgelieferte
Webserver holt und erneuert das Zertifikat dann selbst (Let's Encrypt), leitet
`http://` auf `https://` um und weist Browser an, die Adresse künftig nur noch
verschlüsselt aufzurufen.

Kann der Server nicht aus dem Internet erreichbar sein (reiner Betrieb im
Firmennetz), erhält er auf diesem Weg kein Zertifikat. Dann gehört ein
eigener HTTPS-Proxy des Unternehmens davor; die dazugehörigen Einstellungen
stehen in [Abschnitt 10](#10-netzwerk--firewall).

**Anderer Port:** `PROCWORKS_HTTP_PORT` und `PROCWORKS_HTTPS_PORT` in
`deploy\.env` legen fest, auf welchem Port der Server lauscht. Mit
`PROCWORKS_HTTPS_PORT=8443` gehört der Port zur Adresse, die Sie weitergeben:
`https://prozesse.meine-firma.de:8443`. Wer `http://` aufruft, landet nicht dort:
Der Webserver leitet auf `https://` ohne Portangabe um, also auf den
Standardport 443. Für das Zertifikat müssen die Ports 80 und 443 der Domain aus
dem Internet trotzdem auf diesen Server führen.

### 5.4 Verbindungsziele der Oberfläche einschränken (empfohlen)

Der Webserver teilt dem Browser mit, welche Server die Oberfläche ansprechen
darf. Ohne Angabe sind das der eigene Server und jede HTTPS-Adresse, damit auch
ein Firmen-Login ohne weitere Einstellung funktioniert. Wir empfehlen, das auf
die Ziele zu begrenzen, die Ihre Installation braucht – eine Zeile in
`deploy\.env`:

- **Anmeldung mit Passwort** (Standard): nur der eigene Server.

  ```ini
  CSP_CONNECT_SRC=self
  ```

- **Firmen-Login** (`PROCWORKS_AUTH=jwt`): zusätzlich die Adresse des
  Anmeldedienstes, also der Rechner aus `PROCWORKS_JWT_TOKEN_URL`.

  ```ini
  CSP_CONNECT_SRC=https://login.ihre-firma.de
  ```

Der eigene Server ist immer erlaubt. Mehrere Adressen trennen Sie durch
**Leerzeichen**, nicht durch Kommas; ist der Wert nicht lesbar, gilt nur der
eigene Server. Was gilt, zeigt nach dem Start (Abschnitt 6) die Angabe
`connect-src` in der Ausgabe von `curl.exe -I http://localhost/`. Schlägt danach
der Firmen-Login fehl, fehlt die Adresse des Anmeldedienstes oder sie ist falsch
geschrieben. Webhooks und andere Anbindungen betrifft die Einstellung nicht:
Die verschickt der Server, nicht der Browser.

---

## 6. Stack starten

Aus `C:\ProcWorks`:

```powershell
docker compose -f deploy/docker-compose.full.yml up -d
```

- Beim ersten Start lädt Docker die fertigen Images von `ghcr.io` (die Version
  dieses Checkouts, bei der Veröffentlichung auf bekannte Sicherheitslücken
  geprüft); nur das Image der Datensicherung entsteht auf Ihrem Server.
  Bereitgestellt wird immer nur die aktuelle Version; ältere Versionen sind
  nicht mehr verfügbar.
- `-d` startet im Hintergrund.
- Nur wer den Quelltext selbst ändert, baut mit `up --build -d` aus dem Checkout.

Der API-Container wendet beim Start automatisch die Datenbank-Migrationen an und
legt den Initial-Admin an.

Status der Container ansehen:

```powershell
docker compose -f deploy/docker-compose.full.yml ps
```

Alle Container sollten `running` (bzw. `healthy`) sein.

---

## 7. Funktion prüfen

1. API-Gesundheit prüfen:

   ```powershell
   curl http://localhost/api/health
   ```

   Erwartete Antwort: `{"status":"ok","version":"1.35.0"}` – mit der Nummer
   Ihrer Version.

   Ob die API auch ihre Datenbank erreicht, zeigt
   `curl http://localhost/api/ready` (`{"status":"ready"}`; bei einem
   Datenbankausfall Status 503).

2. Im Browser die Oberfläche öffnen:
   - mit HTTPS (Abschnitt 5.3): `https://prozesse.meine-firma.de`
   - ohne (nur Test am eigenen Rechner): `http://localhost`

Es erscheint direkt das **Login-Fenster**.

---

## 8. Erstmalig anmelden und Logins anlegen

1. Das **Einmal-Passwort** des Administrators aus dem Log des Servers lesen
   (es steht hinter `temporary password=`):

   ```powershell
   docker compose -f deploy/docker-compose.full.yml logs api | Select-String "Initial admin"
   ```

   Dann anmelden mit **Login** `admin` und diesem Passwort.
2. Das System verlangt sofort die Vergabe eines **eigenen Passworts**
   (mind. 8 Zeichen). Danach ist man direkt angemeldet.
3. Weitere Benutzer anlegen:
   - In die **Ressourcensicht** wechseln, einen **Agenten** anlegen
     (z. B. „Erika Musterfrau").
   - In der Agentenzeile auf **„Login"** klicken. Der Login-Name wird aus dem
     Namen vorgeschlagen (`erika.musterfrau`), Rollen auswählen, anlegen.
   - Das **Initialpasswort** wird **einmalig** angezeigt (mit Knopf
     „Kopieren“) – notieren und der Person sicher mitteilen. Sie vergibt beim
     ersten Login ihr eigenes Passwort.
   - Hat eine Person schon einen Login, steht in ihrer Zeile „Login: …“ statt
     des Knopfs.
4. Bestehende Logins verwalten: **Administration → Benutzer** listet alle
   Logins mit Rollen, zugeordneter Person und dem Hinweis „muss Passwort
   ändern“. Dort lässt sich ein **Passwort zurücksetzen** (das neue
   Initialpasswort erscheint einmalig, bestehende Anmeldungen enden) oder ein
   Login **löschen** (die Person im Organisationsmodell bleibt erhalten). Den
   eigenen Login und den letzten Administrator-Login kann man nicht löschen.

**Was eine Rolle sieht.** Vergeben Sie jede Rolle bewusst – auch die lesenden:

| Rolle | Sieht | Kann |
| --- | --- | --- |
| **Bearbeiter** | die eigenen Aufgaben und die Vorgänge, an denen die Person beteiligt ist; dazu die Kennzahlen als reine Summen über alle Vorgänge (Anzahl, Durchlaufzeiten, Schrittnamen – keine Inhalte, keine Personen) | Aufgaben übernehmen und abschließen |
| **Leser** | **alle** Vorgänge im Monitoring, alle Auswertungen und das **gesamte Audit-Protokoll** (wer hat wann was getan, über alle Prozesse); außerdem die Namen der Tabellen und Spalten angebundener Systeme und die Installationskennung | nichts ändern |
| **Modellierer** | alles, was der Leser sieht | Prozesse, Daten und Organisation pflegen, Vorgänge beaufsichtigen |
| **Administrator** | alles | zusätzlich Benutzer, Sicherung und Systemeinstellungen verwalten |

„Leser“ ist damit eine **Aufsichtsrolle** (Revision, Prozessverantwortliche,
Geschäftsleitung) und kein Gastzugang: Wer nur die eigenen Aufgaben sehen soll,
bekommt die Rolle Bearbeiter.

> Das Einmal-Passwort ist nach dieser ersten Anmeldung wertlos. Wer Login und
> Startpasswort des ersten Administrators stattdessen vorgeben muss (etwa für
> eine automatisierte Einrichtung), findet die Einstellungen
> `PROCWORKS_ADMIN_LOGIN` und `PROCWORKS_ADMIN_PASSWORD` in
> `deploy\.env.example`; die Zeile mit dem Passwort danach wieder entfernen.

### 8.1 Optional: Beispieldaten zum Ausprobieren laden

Damit alle Funktionen sofort sichtbar werden, kann der Administrator fertige
Beispieldaten laden (eine Organisation, zwei Prozesse, drei Vorgänge – zwei
laufend, einer abgeschlossen):

1. Als **Administrator** anmelden.
2. In die Sicht **Administration** wechseln und zum Bereich **„Wartung"**
   scrollen.
3. **„Beispieldaten laden"** klicken und bestätigen.

Im selben Bereich liegt **„Order-to-Cash-Beispiel laden"**: ein umfangreicherer
Datensatz mit einem vollständigen Geschäftsprozess (Angebot → Auftrag →
Lieferung → Rechnung → Zahlungseingang → Mahnwesen), sechs Prozessen, einer
eigenen Beispielfirma und neun vorbereiteten Vorgängen. Beide Datensätze lassen
sich auch nacheinander laden; jedes Laden setzt vorher alle Daten zurück.

Anschließend stehen sechs **Testbenutzer** zum Anmelden bereit. Ihr gemeinsames
Passwort vergibt ProcWorks bei jedem Laden neu und zufällig; die Oberfläche zeigt
es nach dem Laden **einmal** an – notieren Sie es gleich:

| Login | Rolle |
| --- | --- |
| `mara.modell` | Modellierer |
| `erika.sander` | Bearbeiter (hat offene Aufgaben) |
| `tom.berger` | Bearbeiter / Leitung (genehmigt) |
| `paul.klein` | Bearbeiter / Einkauf (Beschaffungsantrag) |
| `sabine.chef` | Bearbeiter / Geschäftsleitung (genehmigt Toms Anträge) |
| `vera.viewer` | Leser (sieht Monitoring und Audit-Protokoll aller Vorgänge, ändert nichts) |

Über **„Auf Null zurücksetzen"** im selben Bereich werden alle Daten **und** die
Testbenutzer wieder entfernt. **Vor dem Produktivbetrieb** unbedingt
zurücksetzen, damit keine Demo-Logins bestehen bleiben – oder die Testbenutzer
unter **Administration → Benutzer** einzeln löschen bzw. ihnen neue Passwörter
geben.

---

## 9. Betrieb

### Automatischer Start nach Server-Neustart

- Die Container sind mit `restart: unless-stopped` konfiguriert und starten
  automatisch wieder, **sobald Docker läuft**.
- Damit Docker selbst automatisch startet: In **Docker Desktop → Settings →
  General** die Option **„Start Docker Desktop when you log in"** aktivieren.
  Für unbeaufsichtigte Server empfiehlt sich zusätzlich ein automatischer Login
  bzw. der Betrieb von Docker Engine als Dienst in WSL2.

### Logs ansehen

```powershell
docker compose -f deploy/docker-compose.full.yml logs -f api
```

(`Strg + C` beendet die Anzeige, nicht die Container.)

Die Protokolle wachsen nicht unbegrenzt: Je Container bleiben höchstens fünf
Dateien zu 10 MB, die älteste wird verworfen. Sollen die Anfragen eines
längeren Zeitraums nachlesbar bleiben, setzen Sie `PROCWORKS_LOG_MAX_SIZE`
bzw. `PROCWORKS_LOG_MAX_FILES` in `deploy/.env` (Vorlage: `deploy/.env.example`).

### Stoppen / Starten

```powershell
# stoppen (Daten bleiben erhalten)
docker compose -f deploy/docker-compose.full.yml down

# wieder starten
docker compose -f deploy/docker-compose.full.yml up -d
```

### E-Mail und Anbindungen einrichten

Der Mailserver und Zugänge für andere Programme sind Einstellungen in
`deploy\.env` (Abschnitt 5.2). Für E-Mail-Benachrichtigungen (Werte Ihres
Mailservers):

```ini
PROCWORKS_SMTP_HOST=smtp.ihre-firma.de
PROCWORKS_SMTP_PORT=587
PROCWORKS_SMTP_USER=procworks@ihre-firma.de
PROCWORKS_SMTP_PASSWORD=geheim
PROCWORKS_MAIL_FROM=procworks@ihre-firma.de
```

Speichern und den Stack neu starten:

```powershell
docker compose -f deploy/docker-compose.full.yml up -d
```

In der Verwaltung zeigt der Bereich **„E-Mail-Ausgang"**, ob Mails versendet
werden; ohne Mailserver erscheinen sie als „verworfen – kein Mailserver“ (und
werden auch nach späterer Einrichtung nicht nachgeschickt). Zugänge für Worker und andere Programme (Maschinen-Tokens) werden in
derselben Datei eingetragen, siehe README, Abschnitt „Einstellungen“.

Das Zertifikat des Mailservers wird geprüft: `PROCWORKS_SMTP_HOST` muss der
Name sein, auf den es ausgestellt ist. Stammt es von einer eigenen
Zertifikatsstelle Ihres Unternehmens, legen Sie deren PEM-Datei in den Ordner
`deploy\certs\` und ergänzen `PROCWORKS_SMTP_CA_FILE=/certs/firmen-ca.pem`
(Dateiname wie abgelegt). Besteht der Mailserver die Prüfung nicht, wird
nichts versendet; der Grund steht im „E-Mail-Ausgang“.

Verlangt Ihr Mailserver in der Begrüßung einen Rechnernamen oder prüft er
die Begrüßung (HELO-Prüfung), ergänzen Sie
`PROCWORKS_SMTP_EHLO_NAME=procworks.ihre-firma.de` (vollständiger DNS-Name
des Servers) oder ein Adressliteral in eckigen Klammern wie `[192.0.2.10]`.
Ohne diese Zeile meldet sich ProcWorks mit der IP-Adresse seiner Verbindung –
unter Docker ist das die Adresse des Containers im Docker-Netz (etwa
`[172.18.0.3]`), nicht die Adresse Ihres Servers. Ein ungültiger Wert
(z. B. eine IP-Adresse ohne Klammern) verhindert den Start mit einer Meldung,
die die Variable und den Grund nennt.

Jeder Schritt der Verbindung zum Mailserver darf höchstens 10 Sekunden
dauern, eine ganze Sitzung höchstens 2 Minuten. Für die Bestätigung nach dem
eigentlichen Mailinhalt wartet ProcWorks länger, bis zu 60 Sekunden – viele
Mailserver prüfen den Inhalt (Viren, Spam), bevor sie bestätigen. Kommt die
Bestätigung noch später oder dauert die ganze Sitzung länger als 2 Minuten,
gilt der Versuch als fehlgeschlagen, und ProcWorks schickt die Mail nach einer
Pause noch einmal – mit derselben `Message-ID`, sodass der Empfänger sie als
Doppel erkennen kann.
**Anzeige während einer Zustellung:** Bevor ProcWorks eine Mail sendet,
reserviert es den Eintrag für 5 Minuten (damit kein zweiter Vorgang dieselbe
Mail gleichzeitig sendet). In dieser Zeit zeigt der E-Mail-Ausgang ihn als
„ausstehend“ mit einem Versuch mehr, und „Fällige jetzt senden“ lässt ihn
unberührt – er ist ja nicht fällig. Ist die Mail versendet, steht er auf
„versendet“. Bricht der Server mitten im Versand ab (Neustart), bleibt der
Eintrag bis zum Ende der 5 Minuten so stehen und wird dann erneut gesendet
(mit derselben `Message-ID`). Ein Eintrag, der einige Minuten „ausstehend“
zeigt, ist also kein Fehler; erst „fehlgeschlagen“ nach allen Versuchen
verlangt eine Prüfung der Mailserver-Einstellungen.

### Datenbankverbindungen

Alle Teile der API teilen sich einen Verbindungsvorrat zur Datenbank. Ein
API-Prozess öffnet höchstens `PROCWORKS_DB_POOL_SIZE` +
`PROCWORKS_DB_MAX_OVERFLOW` Verbindungen (Standard 10 + 10 = 20); sind alle
belegt, wartet eine Anfrage bis zu `PROCWORKS_DB_POOL_TIMEOUT` Sekunden
(Standard 30) und meldet dann „vorübergehend nicht verfügbar“ (503). Für den
mitgelieferten Stack mit einem API-Prozess passt der Standard.

Ein einzelner Datenbankbefehl darf höchstens `PROCWORKS_DB_STATEMENT_TIMEOUT`
Sekunden dauern (Standard 30, `0` = ohne Grenze, höchstens 3600); danach bricht
die Datenbank ihn ab und die Anfrage meldet ebenfalls 503, ohne etwas zu
ändern. So hängt keine Anfrage, wenn etwa eine Wartungssitzung eine Tabelle
gesperrt hält. Die Sicherung und die Datenbank-Updates beim Start sind davon
nicht betroffen. Reagiert der Datenbankserver gar nicht mehr (eingefroren,
Netzwerk unterbrochen), meldet `/api/ready` das nach spätestens 5 Sekunden mit
503; andere Anfragen gibt die API nach `PROCWORKS_DB_STATEMENT_TIMEOUT` plus
höchstens 10 Sekunden mit 503 auf (bei `0` warten sie, bis die Datenbank wieder
antwortet).

Wer mehrere API-Prozesse betreibt, muss deren **Uhren synchron halten** (NTP
bzw. Windows-Zeitdienst auf allen Rechnern; Container übernehmen die Uhr ihres
Rechners). Zustellungen werden für eine feste Zeit reserviert, und jeder
Prozess vergleicht das Ende der Reservierung mit seiner eigenen Uhr: Geht
eine Uhr um mehr als eine Minute vor, kann ein Prozess eine noch laufende
Zustellung ein zweites Mal ausführen.

Wer mehrere API-Prozesse gegen dieselbe Datenbank betreibt, rechnet:
**Anzahl Prozesse × (Pool + Überlauf) < `max_connections` von PostgreSQL**
(Standard 100), mit Reserve für Sicherung und Verwaltungswerkzeuge – zwei
Prozesse mit dem Standard brauchen also bis zu 40 Verbindungen. Die Werte
gehören wie oben in `deploy/.env`; erlaubt sind einfache Zahlen (Pool 1–100,
Überlauf 0–100, Wartezeit 1–300 Sekunden). Ein ungültiger Wert (etwa `0`,
eine negative Zahl, `1_0` oder `1e-9`) verhindert den Start der API, die
Meldung steht im Log.

### Eskalationen

Ob eine modellierte Eskalationsstufe fällig ist, prüft die API im Hintergrund
in einem festen Takt, standardmäßig **einmal je Minute**; eine Stufe feuert
also bis zu einer Minute nach ihrem Fälligkeitszeitpunkt (Arbeitslisten und
Monitoring zeigen sie danach). Der Takt ist in `deploy/.env` einstellbar:

```ini
PROCWORKS_ESCALATION_SWEEP_SECONDS=60
```

`0` schaltet die Prüfung in diesem API-Prozess ab (Eskalationen feuern dann
nur noch über den Administrator-Aufruf `POST /admin/escalations/sweep`);
erlaubt sind sonst 1 bis 86 400 Sekunden (einfache Zahl, etwa `30` oder
`7.5`). Ein ungültiger Wert – auch ein Takt unter einer Sekunde – verhindert
den Start der API,
die Meldung steht im Log. Mehrere API-Prozesse dürfen die Prüfung alle
ausführen – jede Stufe feuert trotzdem genau einmal.

### Datenbank-Passwort ändern

Auf einer **bestehenden** Installation genügt es nicht, `PROCWORKS_DB_PASSWORD`
in `deploy\.env` einzutragen: Die Datenbank übernimmt die Angabe nur, wenn sie
zum allerersten Mal startet. Danach kennt sie weiter ihr bisheriges Passwort,
und Server und Datensicherung kämen mit dem neuen nicht mehr hinein. Deshalb
in dieser Reihenfolge:

1. Eine Sicherung anlegen (Abschnitt „Datensicherung“).
2. Das Passwort **in der Datenbank** ändern. Der Befehl fragt das neue Passwort
   zweimal ab, es erscheint dabei weder auf dem Bildschirm noch im
   Befehlsverlauf:

   ```powershell
   docker compose -f deploy/docker-compose.full.yml exec postgres psql -U process -d procworks -c "\password process"
   ```

   (`process` ist der Name des Datenbankkontos; wer bei der Erstinstallation
   `PROCWORKS_DB_USER` gesetzt hat, nimmt an beiden Stellen diesen Namen.)
3. **Dasselbe** Passwort in `deploy\.env` eintragen:

   ```ini
   PROCWORKS_DB_PASSWORD=<das-neue-passwort>
   ```

4. Den Stack neu erzeugen, damit Server und Datensicherung es übernehmen:

   ```powershell
   docker compose -f deploy/docker-compose.full.yml up -d
   ```

5. Prüfen: `curl http://localhost/api/ready` antwortet mit `{"status":"ready"}`.

Antwortet die API danach nicht und nennt ihr Log einen Anmeldefehler der
Datenbank („password authentication failed“), stimmen Datenbank und
`deploy\.env` nicht überein: Schritt 2 und 3 mit demselben Passwort
wiederholen. Daten gehen dabei nicht verloren.

### Update auf eine neue Version

Vorher eine Sicherung anlegen (Abschnitt „Datensicherung“). Dann:

```powershell
cd C:\ProcWorks
git fetch origin
git reset --hard origin/main
docker compose -f deploy/docker-compose.full.yml pull
docker compose -f deploy/docker-compose.full.yml build backup
docker compose -f deploy/docker-compose.full.yml up -d
```

`git fetch` und `git reset --hard` holen den Stand der neuen Version, `pull`
lädt deren Images, `build backup` erneuert das Image der Datensicherung (es
entsteht auf Ihrem Server), `up -d` tauscht die Container aus. Migrationen werden beim
Start automatisch angewendet. Ihre Einstellungen in `deploy/.env` bleiben
erhalten, weil diese Datei nicht zum Repository gehört. **Steht dort oder in
der Umgebung ein `PROCWORKS_VERSION`, bitte entfernen** – sonst bleibt die
Installation auf der alten Version, deren Images nicht mehr bereitgestellt
werden. Eigene Änderungen an
Dateien des Repositories (etwa an der Compose-Datei) überschreibt der Befehl
dagegen – solche Anpassungen gehören in `deploy/.env`.

> **Haben Sie früher Einstellungen direkt in der Compose-Datei eingetragen**
> (Datenbank-Passwort, Domain für HTTPS, Ports, Passphrase oder Kopierbefehl der
> Datensicherung, Signatur-Geheimnisse für Webhooks)? Ältere Fassungen dieser Anleitung haben das so beschrieben.
> Übertragen Sie diese Werte **vor** dem Update nach `deploy\.env` (Vorlage:
> `deploy\.env.example`, sie liegt nach dem `git reset` im Ordner `deploy`) –
> sonst gelten nach dem Update wieder die Standardwerte: kein HTTPS, keine
> Verschlüsselung der Sicherungen, und der Server erreicht eine Datenbank mit
> geändertem Passwort nicht mehr. **Signatur-Geheimnisse mit eigenem Namen**
> gehören zusätzlich in eine eigene Zusatzdatei
> ([Integrations-Leitfaden](Integrations-Leitfaden.md), Abschnitt 1.2) – ohne
> sie gehen Webhooks nach dem Update ohne Signatur hinaus. Ob Ihre Compose-Datei von Hand geändert
> wurde, zeigt vor dem Update `git status` bzw.
> `git diff deploy/docker-compose.full.yml`.

Nach dem Update lohnt ein Blick ins Log der API
(`docker compose -f deploy/docker-compose.full.yml logs api`): Meldet es
„person(s) have more than one login“, hat eine Person aus der Zeit vor dieser
Regel mehrere Logins. Sie bleiben erhalten; löschen Sie die überzähligen in
der Benutzerverwaltung – für diese Person lässt sich kein weiterer Login
anlegen.

> **Warum nicht `git pull`?** Das Repository enthält immer nur die aktuelle
> Version, ohne die Historie älterer Versionen. `git pull` meldet deshalb
> einen Fehler („refusing to merge unrelated histories“ oder „divergent
> branches“); der Weg oben funktioniert von jeder älteren Version aus.
> Ältere Versionen enthalten Fehler, die in der aktuellen Version behoben
> sind – welche, steht in der
> [Versionshistorie](Versionshistorie.md).

### Datensicherung (automatisch)

Der mitgelieferte Stack enthält einen **`backup`-Dienst**, der **ohne weitere
Einrichtung** täglich (02:00 UTC) eine konsistente Sicherung der Datenbank
erstellt, sie mit Prüfsumme und Versionsangaben versieht und alte Sicherungen
nach dem Großvater-Vater-Sohn-Schema ausdünnt (14 tägliche, 8 wöchentliche,
6 monatliche). Die Sicherungen liegen im Docker-Volume `procworks_backups`.

Vorhandene Sicherungen ansehen:

```powershell
docker compose -f deploy/docker-compose.full.yml exec backup ls -lh /backups
```

Sofort eine Sicherung auslösen (der Zeitplan-Dienst führt sie binnen ~30 s aus):

```powershell
docker compose -f deploy/docker-compose.full.yml exec backup touch /backups/.run-now
```

**Wiederherstellen** (ersetzt die Datenbank – API vorher stilllegen). Auf einer
bestehenden Installation ist die Datenbank nie leer, deshalb gehört `--force`
dazu; es hebt aber auch die Prüfung auf offene Verbindungen auf – die API muss
also wirklich gestoppt sein (`ps api` zeigt sie nicht als laufend):

```powershell
docker compose -f deploy/docker-compose.full.yml stop api
docker compose -f deploy/docker-compose.full.yml ps api
docker compose -f deploy/docker-compose.full.yml run --rm `
  --entrypoint /opt/backup/restore.sh backup --latest --yes --force
docker compose -f deploy/docker-compose.full.yml up -d api
```

> **Dringend empfohlen:** Das Volume `procworks_backups` zusätzlich **außer Haus**
> kopieren (eine Sicherung auf demselben Server überlebt keinen Totalausfall).
> Alle Details – Aufbewahrung feinjustieren, Verschlüsselung, Off-Site-Kopie,
> Selbsttest, Kubernetes – stehen im
> [Betriebs-Backup-Leitfaden](./Betriebs-Backup-Leitfaden.md).

---

## 10. Netzwerk / Firewall

- Lokaler Zugriff funktioniert ohne Anpassung.
- Für den Zugriff aus dem Netzwerk zuerst **HTTPS einschalten**
  ([Abschnitt 5.3](#53-https-einschalten)) – über Port 80 allein läuft alles
  unverschlüsselt. Dann in der **Windows Defender Firewall** beide Ports
  freigeben: **443/TCP** für die Oberfläche, **80/TCP** für das Ausstellen
  des Zertifikats und die Umleitung auf `https://`:

```powershell
New-NetFirewallRule -DisplayName "ProcWorks HTTPS" -Direction Inbound -Protocol TCP -LocalPort 443 -Action Allow
New-NetFirewallRule -DisplayName "ProcWorks HTTP"  -Direction Inbound -Protocol TCP -LocalPort 80  -Action Allow
```

Der Stack veröffentlicht die Ports 80 und 443 auf allen Netzwerkadressen des
Servers – nötig für den Zugriff aus dem Netz und für das Zertifikat. Steht
ein eigener HTTPS-Proxy auf demselben Server davor, macht diese Zeile in
`deploy\.env` ProcWorks nur noch über ihn erreichbar; den Proxy tragen Sie
zusätzlich wie unten beschrieben in `CADDY_TRUSTED_PROXIES` ein:

```ini
PROCWORKS_HTTP_PORT=127.0.0.1:80
```

### Anmeldesperre und Docker Desktop

Nach vielen fehlgeschlagenen Anmeldungen sperrt ProcWorks kurz – je Login und
je Absenderadresse (zuerst 30 Sekunden, bei Wiederholung länger, höchstens
15 Minuten). **Unter Docker Desktop sieht ProcWorks alle Zugriffe unter
derselben Adresse** (der Weiterleitung von Docker Desktop): Die
Absenderadresse eines Rechners kommt dort gar nicht erst im Container an. Dann
treffen rund 20 Fehlversuche – auch mit verschiedenen, erfundenen Logins –
kurzzeitig alle Nutzer. Die Sperre je Login bleibt davon unberührt. Abhilfe:

- **Empfohlen für den Produktivbetrieb:** ProcWorks auf einem Linux-Server mit
  Docker Engine betreiben; dort bleibt die Absenderadresse in der Regel
  erhalten.
- Oder einen eigenen, vorgeschalteten Proxy einsetzen (Lastverteiler oder
  Reverse-Proxy auf dem Host), der `X-Forwarded-For` setzt, und dem
  mitgelieferten Webserver (Caddy) sagen, dass er diesem Proxy glauben darf –
  in `deploy/.env`:

  ```
  CADDY_TRUSTED_PROXIES=10.0.0.5
  ```

  **Diese eine Einstellung genügt:** Webserver und Server richten sich beide
  danach. Mehrere Adressen oder Netze durch Leerzeichen trennen
  (`10.0.0.5 10.1.0.0/16`); stehen mehrere Proxys hintereinander, alle nennen.
  Leer (Standard) glaubt Caddy niemandem und gibt die Adresse weiter, die es
  selbst sieht – wie bisher. Nur Adressen eintragen, über die ausschließlich
  Ihr Proxy kommt: Wer aus einem eingetragenen Netz direkt zugreift, könnte
  sonst eine beliebige Absenderadresse angeben. Unter Docker Desktop ohne
  eigenen Proxy hilft die Einstellung nicht – die Adresse des Rechners kommt
  dort gar nicht erst an.

**`PROCWORKS_TRUSTED_PROXIES`** (in `deploy/.env`) ist nur für Sonderfälle: Sie
legt fest, wessen Angabe `X-Forwarded-For` der Server selbst glaubt – einzelne
Adressen oder Netze, durch **Komma** getrennt, `private` (alle internen Netze)
oder `none`. Ohne Angabe folgt sie `CADDY_TRUSTED_PROXIES`: Geglaubt wird dann
den dort genannten Proxys und dem Docker-Netz des Stacks, in dem der
Webserver-Container läuft; Rechner in Ihrem internen Netz zählen nicht selbst als
Proxy. Ohne eigenen Proxy gilt `private` – im mitgelieferten Stack erreicht nur
der Webserver-Container die API. Das Protokoll der API zeigt beim Start die Zeile
„Trusted proxies follow CADDY_TRUSTED_PROXIES: …“.

Ein eigener Wert ersetzt beides. Er muss deshalb den Proxy **und** das
Docker-Netz des Stacks nennen, zum Beispiel `10.0.0.5,172.18.0.0/16`. Ist der
API-Port (8000) in Ihrem Netz direkt erreichbar, tragen Sie hier nur die Adresse
Ihres Proxys ein. Diese Einstellung entscheidet allein: Der Anwendungsserver im
Container wertet `X-Forwarded-For` nicht selbst aus
(`UVICORN_PROXY_HEADERS=false` im Container voreingestellt). Ein ungültiger Wert
verhindert den Start der API (Meldung im Log).

Das Docker-Netz zeigt dieser Befehl (der Netzname folgt dem Ordner der Compose-Datei):

```powershell
docker network inspect deploy_default --format "{{(index .IPAM.Config 0).Subnet}}"
```

**Protokoll der Anmeldung.** Jede abgelehnte Anmeldung steht mit der Adresse des Absenders im
Protokoll der API (`login failed: …`), eine Sperre ebenso (`login throttled: …`):

```powershell
docker compose -f deploy/docker-compose.full.yml logs api
```

Diese Adressen können personenbezogen sein – begrenzen Sie die Aufbewahrung der Protokolle
(`PROCWORKS_LOG_MAX_SIZE` und `PROCWORKS_LOG_MAX_FILES` in `deploy/.env`).

**Kommt wegen einer Sperre niemand mehr hinein**, hebt ein Neustart der API alle Sperren auf:

```powershell
docker compose -f deploy/docker-compose.full.yml restart api
```

Der Server begrenzt die Kopfzeilen einer Anfrage auf 64 KiB, der mitgelieferte Webserver auf rund
20 KiB. Übliche Anmelde-Tokens liegen weit darunter; bei einem Firmen-Login mit sehr großen Tokens
nehmen Sie beim Anmeldedienst nur die Gruppen auf, die ProcWorks braucht.

---

## 11. Fehlerbehebung

| Symptom | Ursache / Lösung |
| --- | --- |
| `docker` wird nicht gefunden | Neue PowerShell öffnen; Docker Desktop gestartet und „Engine running"? |
| Container startet nicht, Logs zeigen DB-Fehler („password authentication failed“) | Das Passwort in `deploy/.env` (`PROCWORKS_DB_PASSWORD`) passt nicht zu dem der Datenbank – siehe Abschnitt 9, „Datenbank-Passwort ändern“. |
| `wsl --install` schlägt fehl | Virtualisierung im BIOS/UEFI bzw. in der VM aktivieren; danach neu starten. |
| Login-Fenster erscheint nicht | Steht in `deploy/.env` ein anderes `PROCWORKS_AUTH` als `password`? Zeile entfernen und Container neu erzeugen (`up -d`). |
| Anmeldung als `admin` schlägt fehl | Es gilt das Einmal-Passwort aus dem Log der API (Abschnitt 8) – nur bis zur ersten Anmeldung; danach das selbst vergebene. |
| HTTPS-Zertifikat wird nicht ausgestellt | Domain muss per DNS auf den Server zeigen, Ports 80+443 aus dem Internet erreichbar; gültige `ACME_EMAIL` in `deploy/.env` setzen. |
| Ein BPMN-Import meldet „Die Anfrage ist zu groß“ | ProcWorks nimmt Anfragen bis 1 MiB an (eine BPMN-Datei mit rund 1 900 Schritten). Für größere Dateien in `deploy/.env` `PROCWORKS_MAX_BODY_BYTES=2097152` setzen (ganze Zahl in Bytes, ohne Einheit) und `up -d` ausführen. Der Server braucht dann mehr Arbeitsspeicher – der Bedarf einer Anfrage wächst stärker als ihre Größe; den größten erwarteten Import danach einmal ausführen. |
| Eine Einstellung ist nach einem Update „verschwunden“ | Sie stand in der Compose-Datei statt in `deploy/.env` – dort eintragen (Abschnitt 5) und `up -d` ausführen. |

---

## Weiterführend

- Passwort-Login, Rollen und Betriebshinweise im Detail:
  [`core/README.md`](../core/README.md) (Abschnitt „Passwort-Login ohne externen
  IdP"), [`SECURITY.md`](../SECURITY.md).
</content>
