<!-- SPDX-License-Identifier: BUSL-1.1 -->
# Betriebs-Backup-Leitfaden – Sichern & Wiederherstellen

Dieser Leitfaden beschreibt, wie ProcWorks im laufenden Betrieb **gesichert** und
im Ernstfall **wiederhergestellt** wird. Er richtet sich an die Person, die den
Server betreut – Vorwissen zu Datenbanken ist **nicht** nötig.

> ⚠️ **Haftungsausschluss.** ProcWorks wird „wie besehen", ohne jede
> Gewährleistung und Haftung bereitgestellt. Betrieb und Datensicherung erfolgen
> ausschließlich auf eigenes Risiko. Prüfen Sie Ihre Sicherungen regelmäßig durch
> eine echte Wiederherstellung. Vollständiger Text: [DISCLAIMER.md](../DISCLAIMER.md).

---

## Das Wichtigste in Kürze

- **Es ist schon eingerichtet.** Der mitgelieferte Stack sichert **automatisch
  täglich** – Sie müssen nichts starten.
- **Alles in einer Datenbank.** Sämtliche dauerhaften Daten (Prozesse, laufende
  Instanzen, Verlauf/Audit, Organisation, Logins) liegen in **einer** PostgreSQL-
  Datenbank. Eine Sicherung dieser einen Datenbank ist damit **immer in sich
  stimmig** – es gibt keinen „halb gesicherten" Zustand.
- **Zwei Dinge müssen Sie selbst tun:**
  1. Die Sicherungen **außer Haus kopieren** (eine Kopie auf demselben Server
     überlebt keinen Totalausfall).
  2. Die **Zugangsdaten/Konfiguration** getrennt sichern (sie liegen bewusst
     **nicht** in der Datenbank – siehe [Abschnitt 8](#8-was-nicht-in-der-sicherung-steht)).
- **Restore prüfen, nicht hoffen.** Spielen Sie die Sicherung mindestens einmal
  testweise zurück ([Abschnitt 6](#6-selbsttest-einer-sicherung)).
- **Brauchen Sie RPO ≈ 0** (Wiederherstellung auf die Minute genau statt nur auf
  die letzte Nachtsicherung)? Das ist ein fortgeschrittener Zusatz – siehe den
  optionalen [PITR-Leitfaden](./PITR-Leitfaden.md).

---

## 1. Was automatisch passiert

Der Container-Verbund enthält einen Dienst namens **`backup`**. Er:

- erstellt **täglich um 02:00 Uhr (UTC)** eine **konsistente** Sicherung der
  gesamten Datenbank,
- legt zu jeder Sicherung ein **Manifest** ab (Zeitpunkt, Version,
  Datenbank-Schemastand, Prüfsumme `sha256`) zur späteren Überprüfung,
- **dünnt alte Sicherungen aus** nach dem Großvater-Vater-Sohn-Schema:
  standardmäßig **14** tägliche, **8** wöchentliche und **6** monatliche behalten,
- läuft in einem **eigenen** Container: Schlägt eine Sicherung fehl, stört das
  **weder** die Anwendung **noch** die Datenbank.

Die Sicherungen liegen im Docker-Volume **`procworks_backups`** (getrennt vom
Datenbank-Volume, damit ein Volume-Verlust nicht beide trifft). Dateien heißen
`procworks-JJJJ-MM-TTThh-mm.dump` mit passendem `…​.manifest.json`.

---

## 2. Sicherungen ansehen

**In der Oberfläche (am einfachsten):** Als **Administrator** anmelden und die
Sicht **Administration** öffnen; dort steht der Bereich **„Sicherungen"**. Darin
stehen die vorhandenen Sicherungen (Zeitpunkt, App-Version, Größe, verschlüsselt
ja/nein), der Zeitpunkt der letzten erfolgreichen Sicherung – und eine
Schaltfläche **„Jetzt sichern"** ([Abschnitt 3](#3-sofort-eine-sicherung-auslösen)).

> **Welche „App-Version"?** Die Angabe stammt aus der Einstellung
> `PROCWORKS_VERSION` des **`backup`-Dienstes** (unter Kubernetes aus der
> App-Version des Charts, `appVersion` in `Chart.yaml` – nicht der Chart-Version
> `version`), nicht aus der laufenden Anwendung. Im mitgelieferten Stack ist
> das dieselbe Einstellung, die auch die Version der Anwendung wählt – beide
> stimmen also überein. Mit selbst gebauten oder lokal getaggten Images, oder
> wenn die Einstellung nur für einzelne Dienste geändert wurde, kann sie von der
> tatsächlich laufenden Version abweichen; diese meldet die Anwendung selbst
> (`/health`). Für den Restore zählt ohnehin nicht diese Zahl, sondern der
> **Datenbank-Schemastand** der Sicherung ([Abschnitt 5](#5-wiederherstellen-restore)).

**Auf der Kommandozeile:**

```bash
docker compose -f deploy/docker-compose.full.yml exec backup ls -lh /backups
```

Zeitpunkt der letzten **erfolgreichen** Sicherung:

```bash
docker compose -f deploy/docker-compose.full.yml exec backup cat /backups/.last-success
```

> Faustregel für die Überwachung: Ist `.last-success` **älter als ~26 Stunden**,
> lohnt ein Blick ins Log (`docker compose … logs backup`).

**Eine Sicherung sind immer zwei Dateien:** der Stand der Datenbank (`….dump` oder
`….dump.gpg`) und daneben `….manifest.json` mit Prüfsumme und Versionsangaben.
Beide erscheinen erst, wenn beide fertig sind. Ein Stand ohne sein Manifest gilt
nirgends als Sicherung: `--latest` übergeht ihn und nennt ihn im Protokoll („is
not used as a backup and not deleted“), die Übersicht zeigt ihn nicht. **Er wird
nie automatisch gelöscht**, auch nicht von der Aufbewahrung: Jede Sicherung nennt
ihn im Protokoll, bis Sie ihn selbst entfernen. `restore.sh` und `verify.sh` nehmen
ihn auch mit `--file` nicht an, weil Prüfsumme und Versionsangaben fehlen;
einspielen lässt er sich nur von Hand mit `pg_restore` (eine `….dump.gpg` vorher mit
`gpg` entschlüsseln). Kopieren Sie deshalb immer beide Dateien, auch zurück in den
Ordner. Dasselbe gilt, wenn das Manifest **beschädigt** ist, also den Dateinamen oder
eine vollständige Prüfsumme nicht mehr enthält („has a damaged manifest“): Legen Sie
eine unbeschädigte Kopie des Manifests an seine Stelle, etwa die von außer Haus, dann
gilt der Stand wieder als Sicherung.

---

## 3. Sofort eine Sicherung auslösen

Ohne auf 02:00 Uhr zu warten – der Zeitplan-Dienst führt den Lauf binnen ~30 s aus.
**In der Oberfläche:** unter **Administration → „Sicherungen"** die Schaltfläche
**„Jetzt sichern"**. **Auf der Kommandozeile:**

```bash
docker compose -f deploy/docker-compose.full.yml exec backup touch /backups/.run-now
```

Eine so ausgelöste Sicherung zählt nicht zu den täglichen, wöchentlichen oder
monatlichen und verdrängt keine davon. Aufbewahrt werden die **fünf neuesten**,
längstens so lange, wie die Einstellungen in [Abschnitt 4](#4-einstellungen-anpassen-optional)
überhaupt zurückreichen. Dasselbe gilt für die Sicherung des Selbsttests. Soll
ein Stand länger bleiben, etwa der vor einer größeren Umstellung, kopieren Sie die
Sicherung samt ihrer Datei `….manifest.json` an einen eigenen Ort.

---

## 4. Einstellungen anpassen (optional)

Alle Stellschrauben sind Einstellungen in der Datei **`deploy/.env`** (Vorlage
mit allen Einstellungen: `deploy/.env.example`). Die Compose-Datei selbst
bleibt unverändert – jedes Update ersetzt sie, und eine dort eingetragene
Passphrase oder ein Kopierbefehl ginge dabei ohne Meldung verloren:

| Variable | Bedeutung | Standard |
|----------|-----------|----------|
| `BACKUP_CRON` | Zeitplan (`Minute Stunde * * *`) | `0 2 * * *` |
| `BACKUP_KEEP_DAILY` | Anzahl täglicher Sicherungen | `14` |
| `BACKUP_KEEP_WEEKLY` | Anzahl wöchentlicher Sicherungen | `8` |
| `BACKUP_KEEP_MONTHLY` | Anzahl monatlicher Sicherungen | `6` |
| `BACKUP_PASSPHRASE` | gesetzt ⇒ Sicherungen **verschlüsseln** (siehe [7.2](#72-verschlüsselung)) | leer |
| `BACKUP_SYNC_CMD` | Befehl für die **Off-Site-Kopie** (siehe [7.1](#71-off-site-kopie)) | leer |
| `BACKUP_ALERT_WEBHOOK` | URL, an die Erfolg/Fehlschlag gemeldet wird (siehe [4.1](#41-erfolg-und-fehlschlag-melden)) | leer |

Beispiel für `deploy/.env`:

```ini
BACKUP_KEEP_DAILY=30
BACKUP_PASSPHRASE=<eine-lange-zufällige-passphrase>
```

Die drei Werte `BACKUP_KEEP_*` sind ganze Zahlen ohne Zusatz (`14`, nicht
`14 Tage`). `0` schaltet die Stufe ab; die neueste Sicherung bleibt immer. Ist ein
Wert keine Zahl, wird weiter gesichert, aber **nichts gelöscht**: Das Protokoll
nennt die Einstellung („no old backup is deleted“), und das Alarmziel erhält
`error` statt `ok`. Achten Sie dann auf den Speicherplatz, bis der Wert stimmt.
Unter Kubernetes steht die Meldung nur im Protokoll des Jobs, der Job selbst gilt
als erfolgreich.

Nach einer Änderung den Dienst neu erzeugen:

```bash
docker compose -f deploy/docker-compose.full.yml up -d backup
```

> `BACKUP_CRON` unterstützt bewusst nur „Minute Stunde" (täglich/stündlich) – die
> übrigen Felder müssen `*` sein. Beispiel „alle zwei Stunden zur vollen Stunde":
> das lässt sich **nicht** ausdrücken; wählen Sie stattdessen eine feste Uhrzeit
> oder stündlich (`0 * * * *`). Ist Minute (0 bis 59) oder Stunde (0 bis 23)
> unbrauchbar, steht beim Start des Dienstes eine Zeile mit `level=error` und
> `BACKUP_CRON` im Protokoll; bis zur Korrektur entstehen dann nur Sicherungen
> auf Anforderung.

### 4.1 Erfolg und Fehlschlag melden

Mit `BACKUP_ALERT_WEBHOOK` in `deploy/.env` schickt der Sicherungsdienst nach
**jeder** Sicherung eine kurze Nachricht an diese Adresse (`POST`, JSON):

```json
{"status": "ok", "message": "backup 2026-07-01T02-00 succeeded", "ts": "2026-07-01T02:00:07Z"}
```

`status` ist `ok` oder `error`; bei `error` nennt `message` den Grund. Auch eine
gescheiterte Off-Site-Kopie meldet `error`, ebenso eine Aufbewahrung, die nicht
lief („was written, but old backups were not deleted“: Die Sicherung ist da), und
ein Lauf, der wegen einer
unbrauchbaren Einstellung (etwa der Datenbankadresse) gar nicht erst beginnt.

- Die Adresse beginnt mit `https://` oder `http://`. Bei `https` muss das
  Zertifikat des Ziels von einer öffentlichen Zertifizierungsstelle stammen –
  eine eigene Zertifizierungsstelle kennt der Dienst nicht.
- **Nach dem Einrichten einmal prüfen:** eine Sicherung auslösen
  ([Abschnitt 3](#3-sofort-eine-sicherung-auslösen)) und nachsehen, ob die
  Nachricht ankommt. Kommt eine Meldung nicht an, bleibt die Sicherung gültig,
  und das Protokoll des Dienstes nennt den Grund („alert not delivered“), aber
  keinen Teil der Adresse. Lehnt das Ziel ab, steht dort nur dessen dreistelliger
  Statuscode, nie sein Text.
- Antwortet das Ziel nicht, gibt der Dienst nach höchstens 20 Sekunden auf.
  Weder die laufende noch eine spätere Sicherung wartet darauf.
- Antwortet die Datenbank beim Verbinden nicht, endet die Sicherung nach
  30 Sekunden mit `error`.
- Wird der Dienst während einer Sicherung gestoppt, räumt sie auf und meldet
  `error`. Dafür hat sie so viel Zeit, wie Docker dem Container lässt (Vorgabe:
  10 Sekunden); dauert es länger als 8 Sekunden, steht im Protokoll „the run did
  not end within 8 seconds“. Beendet Docker den Container dann, fehlt die
  Nachricht, und die letzte vollständige Sicherung bleibt die letzte.
- Fehlt im Ordner der Sicherungsskripte die Datei `lib.sh`, ist keine Nachricht
  möglich; das Protokoll nennt den Grund.
- Antwortet das Ziel mit einer Umleitung (`302`), aber ohne die neue Adresse zu
  nennen, hält der Dienst die Nachricht für zugestellt. Probieren Sie das Ziel
  einmal aus, bevor Sie sich darauf verlassen.
- Fällt der ganze Server aus, meldet auch der Dienst nichts mehr. Lassen Sie
  die Gegenseite deshalb auch dann Alarm schlagen, wenn **einen Tag lang keine
  Nachricht** kam.

---

## 5. Wiederherstellen (Restore)

Ein Restore **ersetzt die gesamte Datenbank** durch den Stand einer Sicherung.
Er läuft in **einer** Transaktion (alles-oder-nichts): Klappt etwas nicht, bleibt
die vorhandene Datenbank **unverändert**. Damit dabei niemand gleichzeitig
schreibt, wird die API vorher gestoppt.

Auf einer **bestehenden Installation** ist die Datenbank nie leer – der Restore
verlangt deshalb dort immer `--force` (ohne bricht er mit „target database is
not empty … pass --force to overwrite it" ab, ohne etwas zu ändern). Nur in eine
frisch angelegte, leere Datenbank genügt `--yes` allein.

```bash
# 1. Anwendung stilllegen (keine Schreiber) und prüfen, dass sie steht:
docker compose -f deploy/docker-compose.full.yml stop api
docker compose -f deploy/docker-compose.full.yml ps api      # darf nicht "running" zeigen

# 2. Optional: Probelauf – prüft Sicherung und Versionsstand, ändert nichts:
docker compose -f deploy/docker-compose.full.yml run --rm \
  --entrypoint /opt/backup/restore.sh backup --latest --yes --force --pre-check-only

# 3. Neueste Sicherung zurückspielen (--yes bestätigt, --force überschreibt
#    die vorhandene Datenbank):
docker compose -f deploy/docker-compose.full.yml run --rm \
  --entrypoint /opt/backup/restore.sh backup --latest --yes --force

# 4. Anwendung wieder starten (wendet nötige Datenbank-Updates automatisch an):
docker compose -f deploy/docker-compose.full.yml up -d api
```

Eine **bestimmte** Sicherung statt der neuesten:

```bash
docker compose -f deploy/docker-compose.full.yml run --rm \
  --entrypoint /opt/backup/restore.sh backup \
  --file procworks-2026-07-01T02-00.dump --yes --force
```

**Schutzmechanismen** – in diesen Fällen bricht der Restore ab, ohne etwas zu
ändern:

- Die Prüfsumme der Sicherung passt nicht zum Manifest (beschädigt/manipuliert).
- Die Datenbank ist nicht erreichbar oder lehnt die Anmeldung ab („no connection
  to the database“; der Grund steht in der Zeile davor).
- Der **Datenbank-Schemastand** der Sicherung ist neuer als der der laufenden
  Installation (die Sicherung stammt aus einer neueren ProcWorks-Version; nur
  „vorwärts" ist auflösbar) → zuerst die passende Version bereitstellen.
- `--yes` fehlt.

Die folgenden Prüfungen hebt **`--force` auf** – sie werden dann nur als
Warnung ins Log geschrieben:

- Die Zieldatenbank ist **nicht leer** (auf einer bestehenden Installation
  immer der Fall – dafür ist `--force` gedacht).
- Es sind noch **andere Verbindungen** zur Datenbank offen (API nicht gestoppt).
  Ohne `--force` verweigert sich der Restore dann; **mit** `--force` schreibt er
  trotzdem („other DB connection(s) present (proceeding due to --force)").
  Deshalb die API in Schritt 1 wirklich stoppen und das prüfen.
- Die Sicherung stammt von einer **neueren PostgreSQL-Hauptversion** als die
  Zieldatenbank.

> **Anmeldungen nach dem Restore:** Ein Restore **beendet alle Sitzungen** –
> nach dem Start der API melden sich alle neu an (siehe
> [Abschnitt 8](#8-was-nicht-in-der-sicherung-steht)).

> **Abgrenzung:** Der Menüpunkt **„Auf Null zurücksetzen"** in der Oberfläche ist
> ein *fachliches* Leeren (Demodaten) – **kein** Restore. Backup/Restore
> arbeiten eine Ebene tiefer auf der ganzen Datenbank.

---

## 6. Selbsttest einer Sicherung

„Eine Sicherung, die man nicht zurückspielen kann, ist wertlos." Der Selbsttest
spielt eine Sicherung in eine **Wegwerf-Datenbank** und prüft sie, **ohne** die
laufende Datenbank anzufassen:

```bash
docker compose -f deploy/docker-compose.full.yml run --rm \
  --entrypoint /opt/backup/verify.sh backup --latest
```

Er prüft genau diese Punkte:

- die Prüfsumme der Sicherung gegen das Manifest,
- dass sich die Sicherung vollständig in eine leere Datenbank einspielen lässt,
- dass jede gespeicherte Instanz auf ein vorhandenes Prozessmodell verweist,
- dass die laufenden Nummern des Ereignis-Verlaufs (Audit) eindeutig sind,
- dass genau ein Datenbank-Schemastand eingetragen ist.

**Nicht** geprüft wird die **Hash-Verkettung** des Ereignis-Verlaufs (ob jedes
Ereignis auf seinen Vorgänger verweist). „OK" heißt also: einspielbar und in den
genannten Punkten stimmig – nicht, dass der Verlauf lückenlos verkettet ist.
Die Verkettung prüft die laufende Anwendung selbst (Abschnitt 6.1).
**Empfehlung:** einmal pro Woche ausführen.

### 6.1 Prüfung der Hash-Kette des Ereignis-Verlaufs

Jedes Ereignis im Verlauf (Audit) nennt den Prüfwert seines Vorgängers. Wird
ein Ereignis nachträglich verändert oder entfernt, bricht die Kette an genau
dieser Stelle. Die Anwendung prüft die ganze Kette auf Anfrage eines Admins:

```bash
TOKEN=$(curl -s -X POST https://<host>/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"login": "admin", "password": "<passwort>"}' | jq -r .token)
curl -s -H "Authorization: Bearer $TOKEN" https://<host>/api/admin/audit-chain
```

Das Feld `status` sagt:

| `status` | Bedeutung | Was tun |
|----------|-----------|---------|
| `intact` | Die Kette ist lückenlos (bzw. alles Offene ist mit einem Anker abgeschlossen). | Nichts. |
| `open` | Die Kette enthält **historische Verzweigungen** (Liste `branches`, je Ereignisnummer `seq` und Zeitpunkt `timestamp`) oder **mehrdeutige Einträge** (Liste `ambiguous_entries`, dazu die betroffenen Felder `fields`). | Prüfen und mit einem Anker abschließen (unten). |
| `defective` | Ein Ereignis wurde verändert oder entfernt, oder ein Prozess hat ohne Sperre angehängt (Liste `defects`, je Art `kind`, Nummer und Zeitpunkt). | Unten „Bei einem Defekt“. |

**Was ist eine historische Verzweigung?** Versionen vor der Einführung dieser
Prüfung konnten bei gleichzeitigen Aktionen zwei Ereignisse an dasselbe
Kettenende hängen. Jedes dieser Ereignisse ist unverändert und für sich
prüfbar; nur die Kette ist an dieser Stelle keine Linie. Der Verlauf wird
grundsätzlich nie umgeschrieben – solche Stellen bleiben deshalb bestehen und
werden mit Zeitpunkt gemeldet. Seit dieser Version hängt jede Aktion unter
einer Sperre an; neue Verzweigungen entstehen nicht mehr. Verzweigungen nach
dem Update gelten deshalb **nicht** als historisch, sondern als Defekt.

**Anker setzen** (einmalig nach dem Update, wenn `open` gemeldet wird): Die
gelisteten Zeitpunkte mit Zeiten gleichzeitiger Nutzung vergleichen, dann mit
Begründung abschließen:

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"reason": "Verzweigungen geprüft: gleichzeitige Aktionen vor dem Update"}' \
  https://<host>/api/admin/audit-chain/anchor
```

Der Anker ist selbst ein Ereignis im Verlauf (mit Admin, Begründung und den
abgeschlossenen Nummern); er ändert nichts Bestehendes. Danach meldet die
Prüfung `intact`, die Verzweigungen bleiben mit `anchored_by` sichtbar. Ist
die Kette `defective`, verweigert die Anwendung den Anker (`409`) – ein Anker
deckt nie eine Veränderung.

Der Anker hält den geprüften Stand fest: jede abgeschlossene Verzweigung und
jedes **Ende einer Verzweigung** (Liste `dead_ends`: ein Ereignis, auf das kein
späteres verweist) mit seinem Hash. Gerade ein solches Ende ließe sich sonst
entfernen oder samt Hash neu schreiben, ohne dass eine Verkettung bricht. Ab
dem Anker meldet die Prüfung deshalb `defective`, wenn ein vom Anker genanntes
Ereignis fehlt oder eine genannte Verzweigung keine mehr ist
(`anchored-branch-missing`), wenn es einen anderen Hash trägt
(`anchored-branch-altered`) oder wenn vor dem Anker ein Ende auftaucht, das er
nicht nennt (`branch-not-anchored`).

**Der Stand vor dem Update ist festgeschrieben.** Das Update hält Anzahl und
Prüfwert aller Ereignisse bis `serialized_since` fest (Feld `historic_events`
der Prüfung). Wird dort später ein Ereignis entfernt, samt Prüfwert neu
geschrieben oder eingeschoben, meldet die Prüfung `defective` mit der Art
`historic-range-changed` – **auch vor dem ersten Anker**, und der Anker wird
verweigert. Die Meldung nennt nur, *dass* sich dieser Bereich geändert hat;
welches Ereignis, zeigt der Vergleich mit einer Sicherung von vor dem Update.
Festgehalten wird der Stand, den das Update vorfindet: Eine Änderung, die
schon **vor** dem Update geschah, gehört dazu. Wer sichergehen will, vergleicht
vor dem ersten Anker einmal mit einer Sicherung von vor dem Update.

**Prüfwert außerhalb der Datenbank festhalten.** Anzahl und Prüfwert stehen
in derselben Datenbank wie die Ereignisse. Wer dort Ereignisse samt Prüfwert
umschreiben kann, kann auch diesen Eintrag neu berechnen – bis zum ersten Anker
bemerkt die Prüfung das nicht. Die Prüfung zeigt deshalb beide Werte
(`historic_events`, `historic_digest`): Notieren Sie sie gleich nach dem Update
außerhalb des Servers (etwa im Betriebshandbuch) und vergleichen Sie sie vor
dem ersten Anker. Jeder Anker hält sie in seinem eigenen Eintrag fest; ändert
sich der Eintrag danach, meldet die Prüfung `defective` mit der Art
`historic-record-changed`. Wer auch den Anker samt allen späteren Ereignissen
umschreibt, bleibt unentdeckt – die Grenze jeder Prüfkette in der eigenen
Datenbank; dagegen hilft nur ein außerhalb aufbewahrter Anker-Eintrag oder eine
Sicherung.

**Was ist ein mehrdeutiger Eintrag?** Der Prüfwert eines Ereignisses wird über
seine Felder gebildet, getrennt durch zwei unsichtbare Steuerzeichen (U+001E,
U+001F). Neue Einträge enthalten diese Zeichen nie: Steht eines davon in einem
eingegebenen Text, speichert der Verlauf dafür das sichtbare Zeichen „␞“ bzw.
„␟“. Frühere Versionen haben den Text unverändert gespeichert. Bei einem
solchen Eintrag belegt der Prüfwert nicht eindeutig, welcher Text in welchem
Feld stand, deshalb meldet ihn die Prüfung als `open`. In der Regel gibt es
keinen, denn die Zeichen lassen sich auf der Tastatur nicht eingeben.
Vergleichen Sie den genannten Eintrag mit einer Sicherung. Stimmt er überein,
schließen Sie ihn mit einem Anker ab. Der Anker hält die Felder des Eintrags
fest; ändern sie sich danach, meldet die Prüfung `defective`
(`anchored-entry-changed`). Taucht vor einem solchen Anker später ein
mehrdeutiger Eintrag auf, den er nicht nennt, meldet sie ebenfalls `defective`
(`ambiguous-not-anchored`).

Zwei gleichzeitig gesendete Anker werden nacheinander geschrieben: Der erste
schließt ab, der zweite erhält `409 AUD.chain-nothing-open`.

**Bei einem Defekt:** Die gemeldete Nummer und den Zeitpunkt notieren, den
Verlauf mit einer Sicherung von vorher vergleichen (Selbsttest, Abschnitt 6)
und klären, wer zu dieser Zeit Zugriff auf die Datenbank hatte. Liegt der
Defekt direkt nach einem Update mit mehreren API-Prozessen
(`unserialized-branch`, `end-mismatch`), lief vermutlich kurz ein Prozess der
Vorversion mit – künftig vor einem Update alle API-Prozesse beenden.

**Empfehlung:** die Prüfung zusammen mit dem Selbsttest einmal pro Woche
ausführen.

---

## 7. Dringend empfohlene Ergänzungen

### 7.1 Off-Site-Kopie

Eine Sicherung, die nur auf demselben Server liegt, überlebt keinen Diebstahl,
Brand oder Totalausfall. Legen Sie nach jeder Sicherung eine Kopie an einen
zweiten Ort (z. B. Netzlaufwerk, S3, ein anderer Server):

1. **Zuerst die Verschlüsselung einrichten** ([7.2](#72-verschlüsselung)) –
   eine Sicherung verlässt den Server nur verschlüsselt.
2. In `deploy/.env` einen `BACKUP_SYNC_CMD` hinterlegen. Der Befehl läuft im
   Container nach jeder Sicherung; das Verzeichnis `/backups` ist die Quelle.
   Beispielhaft (Werkzeug muss im Image vorhanden bzw. ergänzt sein):

   ```ini
   BACKUP_SYNC_CMD=rclone sync /backups remote:procworks-backups --exclude '*.partial'
   ```

   Dateien auf `.partial` sind Reste eines Laufs, der hart beendet wurde. Sie
   bleiben bis zu 24 Stunden im Ordner, gelten nirgends als Sicherung und gehören
   nicht in die Kopie. Nehmen Sie ein anderes Werkzeug, schließen Sie dort alle
   Dateien aus, deren Name auf `.partial` endet.

3. Den Dienst neu erzeugen:

   ```bash
   docker compose -f deploy/docker-compose.full.yml up -d backup
   ```

### 7.2 Verschlüsselung

Eine Sicherung enthält die **gesamte Datenbank**: die Geschäftsdaten aller
Vorgänge, den Ereignis-Verlauf und die Login-Hashes. Ohne Passphrase liegt sie
unverschlüsselt im Sicherungs-Volume.

**Verschlüsseln Sie die Sicherungen, sobald eine Kopie den Server verlässt** –
bei jeder Off-Site-Kopie, auf einem Netzlaufwerk, in einem Cloud-Speicher oder
auf einem Wechselmedium. Wir empfehlen es auch, wenn die Sicherungen auf dem
Server bleiben.

1. In `deploy/.env` eine Passphrase setzen:

   ```ini
   BACKUP_PASSPHRASE=<eine-lange-zufällige-passphrase>
   ```

2. Den Dienst neu bauen und erzeugen (das Image des gebündelten Stacks
   bringt `gpg` mit):

   ```bash
   docker compose -f deploy/docker-compose.full.yml up -d --build backup
   ```

Ab der nächsten Sicherung wird symmetrisch mit GnuPG (AES-256) verschlüsselt
(Dateiendung `.dump.gpg`). **Bereits vorhandene Sicherungen bleiben
unverschlüsselt**, bis die Aufbewahrung sie entfernt; eine Kopie des ganzen
Ordners nimmt sie bis dahin mit.

> **Bewahren Sie die Passphrase getrennt und sicher auf** (Passwort-Manager/
> Tresor) – **ohne sie ist keine Wiederherstellung möglich**. Ist eine Passphrase
> gesetzt, aber die Verschlüsselung nicht möglich (`gpg` fehlt in einem
> eigenen Image, Datenträger voll), **schlägt die Sicherung fehl**, statt
> unverschlüsselt zu schreiben: Im Sicherungsordner bleibt nichts zurück, das
> Protokoll nennt den Grund, und der Alarm wird ausgelöst. Eine lesbare
> Fassung liegt auch während des Laufs nie auf dem Datenträger – die Sicherung
> geht direkt von der Datenbank in die Verschlüsselung.
> Restore/Selbsttest entschlüsseln automatisch (dieselbe `BACKUP_PASSPHRASE`
> muss gesetzt sein). Die dafür entschlüsselte Zwischendatei entfernen sie
> wieder – auch wenn der Vorgang fehlschlägt oder abgebrochen wird.

Fehlt die Passphrase später (etwa weil sie bei einem Update oder Umzug nicht
übertragen wurde), obwohl der Ordner verschlüsselte Sicherungen enthält, wird
weiter gesichert, aber unverschlüsselt. Das Protokoll des Dienstes meldet das
bei jeder Sicherung: „this backup is NOT encrypted, earlier ones are“.

---

## 8. Was **nicht** in der Sicherung steht

Bewusst **nicht** enthalten (weil regenerierbar oder außerhalb der Datenbank):

- **Zugangsdaten & Konfiguration** – Datenbank-Passwort (`DATABASE_URL`),
  Admin-/Token-Werte, Connector- und Webhook-Geheimnisse. Diese stehen in der
  Deployment-Konfiguration (`deploy/.env` / Kubernetes-Secret) und gehören in
  eine **getrennte, gesicherte Ablage** (Passwort-Manager/Tresor). Ohne sie
  gelingt eine vollständige Wiederherstellung nicht.
- **TLS-Zertifikate** (Caddy) – werden bei Bedarf automatisch neu bezogen.

**Die Anmeldungen (Sitzungen)** liegen in der Datenbank (nur als Prüfwert des
Tokens, nie das Token selbst) und stehen damit auch in der Sicherung. Daraus
folgt:

- Nach einem **Neustart** oder Update der API bleiben Angemeldete angemeldet
  (bis die Sitzung abläuft, Standard 12 Stunden nach der Anmeldung,
  einstellbar über `PROCWORKS_SESSION_TTL_MINUTES`).
- Ein **Restore beendet alle Sitzungen**: Er spielt alles zurück außer den
  Sitzungen – die Sitzungstabelle ist danach leer, in derselben Transaktion
  wie der übrige Restore. Damit wird auch keine Sitzung wieder gültig, die
  nach der Sicherung abgemeldet oder deren Login danach gelöscht wurde. Nach
  dem Start der API melden sich alle neu an. (Die Prüfung einer Sicherung in
  einer Wegwerf-Datenbank, Abschnitt 6, spielt sie dagegen vollständig ein.)
- Ein Passwort-Reset oder das Löschen eines Logins beendet dessen Sitzungen.

---

## 9. Kubernetes (Helm)

Wird ProcWorks über das Helm-Chart betrieben, ist die Sicherung ebenfalls
standardmäßig aktiv: ein **`CronJob`** sichert täglich in einen eigenen
persistenten Speicher (PVC). Einstellungen stehen im `backup:`-Block der
`values.yaml` (Zeitplan, Aufbewahrung, Speichergröße, optionale Passphrase).

Die Sicherung verbindet sich mit derselben `DATABASE_URL` wie der Server und
liest sie wie er: Sonderzeichen in Benutzername, Passwort oder
Datenbankname stehen dort prozentkodiert (`%40` für `@`, `%3A` für `:`, `%2F`
für `/`), und Angaben zur
Verbindung wie `?sslmode=verify-full` gelten auch für die Sicherung. Eine
Adresse, die der Server nicht verwenden könnte, lehnt der Job mit dem Grund im
Log ab, ebenso ein unkodiertes `@` hinter dem `?` (außer in Dateipfaden und
freien Texten wie `sslrootcert` oder `application_name`). Nennt die Adresse eine Zertifikatsdatei (`sslrootcert=/pfad/datei`),
binden Sie die Datei unter genau diesem Pfad ein: für die Sicherung über
`backup.extraVolumes` und `backup.extraVolumeMounts`, für den Server über
`api.extraVolumes` und `api.extraVolumeMounts`.

**Verschlüsselung unter Kubernetes:** Das Vorgabe-Image der Sicherung enthält
kein `gpg`. Bauen Sie `deploy/backup/Dockerfile`, legen Sie das Image in Ihre
eigene Registry und tragen Sie es als `backup.image` ein, zusammen mit
`backup.passphraseSecret`. Mit dem Vorgabe-Image oder mit `postgres` ohne Tag
lehnt das Chart eine Passphrase schon beim Installieren ab. Eine Kopie des
Vorgabe-Images in Ihrer eigenen Registry erkennt es nicht; dort schlägt der
Sicherungslauf fehl und nennt das fehlende `gpg` im Log.

Sofort-Sicherung:

```bash
kubectl create job --from=cronjob/<release>-procworks-backup backup-now
```

**Updates:** Das Chart ersetzt die API-Pods standardmäßig auf einen Schlag
(`api.strategy.type: Recreate`): Alle alten Pods enden, bevor die neue Version
startet. Ein Prozess der Vorversion, der kurz neben dem neuen auf derselben
Datenbank liefe, kennte deren Schutzmechanismen nicht und könnte gleichzeitige
Änderungen überschreiben. Das Update hat dadurch eine kurze Ausfallzeit (bis die
neuen Pods bereit sind). `RollingUpdate` nur bewusst einstellen.

**Wiederherstellen.** Der Restore ersetzt die ganze Datenbank; solange er läuft,
darf kein API-Prozess darauf schreiben. `<eigene-werte.yaml>` ist die
Werte-Datei, mit der Sie ProcWorks installiert haben – **sie gehört zu jedem
`helm upgrade`**. Ohne sie setzt Helm alle eigenen Einstellungen auf die
Vorgaben des Charts zurück, auch die Adresse der Datenbank. (Ist die Datei nicht
mehr vorhanden: `helm get values <release> -o yaml > eigene-werte.yaml`; sie
enthält unter Umständen Zugangsdaten und gehört nicht in fremde Hände.)
Verwenden Sie das Chart der Version, die gerade läuft.

```bash
# 1. API anhalten und warten, bis kein API-Pod mehr läuft:
kubectl scale deploy/<release>-procworks-api --replicas=0
kubectl wait --for=delete pod --timeout=120s \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=api

# 2. Restore starten; die API bleibt dabei angehalten (api.replicaCount=0):
helm upgrade <release> ./deploy/helm -f <eigene-werte.yaml> \
  --set api.replicaCount=0 \
  --set backup.restore.enabled=true \
  --set backup.restore.force=true \
  --set backup.restore.file=procworks-2026-07-01T02-00.dump

# 3. Ergebnis abwarten: „database restored to backup …“ (startet der Pod noch,
#    den Befehl nach einigen Sekunden wiederholen)
kubectl logs -f job/<release>-procworks-backup-restore

# 4. Zurück zum Normalbetrieb: entfernt den Restore-Job und startet die API
#    in der gewohnten Anzahl. Sie wendet nötige Datenbank-Updates selbst an.
helm upgrade <release> ./deploy/helm -f <eigene-werte.yaml>
```

- **`api.replicaCount=0` gehört dazu:** Ein `helm upgrade` setzt die Anzahl der
  API-Pods auf den Wert der Einstellungen, auch wenn `kubectl scale` sie vorher
  auf 0 gestellt hat. Fehlt die Angabe, lehnt das Chart den Aufruf ab, ohne
  etwas zu ändern.
- **`backup.restore.force=true`** ist auf einer bestehenden Installation immer
  nötig: Ihre Datenbank ist nie leer, und ohne die Angabe bricht der Job mit
  „target database is not empty" ab, ohne etwas zu ändern. Mit ihr warnt der Job
  nur noch, wenn andere Programme mit der Datenbank verbunden sind – halten Sie
  eigene Werkzeuge vorher an.
- Ohne `backup.restore.file` spielt der Job die neueste Sicherung zurück.
- Scheitert der Restore, bleibt die Datenbank unverändert; der Grund steht im
  Protokoll des Jobs. Schritt 4 stellt auch dann den Normalbetrieb wieder her.
- Liegt die Installation in einem eigenen Namespace, an jeden Befehl
  `-n <namespace>` anhängen. Mit `fullnameOverride` heißen die Objekte
  `<fullnameOverride>-api` und `<fullnameOverride>-backup-restore`.

---

## 10. Kurz-Checkliste

- [ ] Läuft der `backup`-Dienst? (`docker compose … ps` / `kubectl get cronjob`)
- [ ] Ist `.last-success` jünger als 26 h?
- [ ] Werden die Sicherungen **außer Haus** kopiert? (`BACKUP_SYNC_CMD`)
- [ ] Sind Sicherungen für die Ablage außer Haus **verschlüsselt**? (`BACKUP_PASSPHRASE`)
- [ ] Sind **Zugangsdaten/Konfiguration** getrennt gesichert?
- [ ] Wurde ein **Restore** schon einmal echt geübt? (Abschnitt 6)
- [ ] Meldet die Prüfung der Hash-Kette `intact`? (Abschnitt 6.1)
