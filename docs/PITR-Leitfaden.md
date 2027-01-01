<!-- SPDX-License-Identifier: BUSL-1.1 -->
# PITR-Leitfaden – Point-in-Time-Recovery (fortgeschritten, optional)

Dieser Leitfaden beschreibt **Stufe 2** der Datensicherung: physische
Basissicherung plus kontinuierliche **WAL-Archivierung**, mit der sich die
Datenbank auf einen **beliebigen Zeitpunkt** zurücksetzen lässt (Point-in-Time-
Recovery, RPO ≈ 0). Er ist **optional** und **nicht** Teil des mitgelieferten
Standard-Stacks – die tägliche logische Sicherung (Stufe 1, siehe
[Betriebs-Backup-Leitfaden](./Betriebs-Backup-Leitfaden.md)) läuft davon
unabhängig weiter und genügt den meisten Betrieben.

> ⚠️ **Für erfahrene Betreiber.** PITR verändert die PostgreSQL-Konfiguration,
> braucht zusätzlichen Speicher und **muss geübt werden**. Richten Sie es in
> einer Testumgebung ein und spielen Sie mindestens einmal eine Wiederherstellung
> durch, bevor Sie sich darauf verlassen. ProcWorks wird ohne jede Gewährleistung
> bereitgestellt ([DISCLAIMER.md](../DISCLAIMER.md)).

---

## 1. Wann PITR – und wann nicht

| | Stufe 1 (Standard) | Stufe 2 (PITR) |
|---|---|---|
| Verfahren | tägliches `pg_dump` | Basissicherung + WAL-Archiv |
| Max. Datenverlust (RPO) | = Sicherungsintervall (Std./Tag) | ≈ 0 (bzw. `archive_timeout`) |
| Aufwand | wartungsarm, out-of-the-box | Konfiguration, WAL-Ablage, Übung |
| Versionsbindung | portabel (auch Major-Wechsel) | an die **PostgreSQL-Major-Version** gebunden |
| Empfehlung | für die meisten Betriebe ausreichend | nur bei strengen RPO-Zielen |

- **Managed-Datenbank (RDS/Azure DB):** PITR bitte über den **nativen**
  Mechanismus des Anbieters aktivieren – nicht über diese Anleitung. Diese
  richtet sich an die **selbst betriebene**, gebündelte PostgreSQL.
- **Beides ist kein Ersatz füreinander:** WAL-Archivierung sichert die
  fortlaufenden Änderungen; die logischen `pg_dump`-Sicherungen bleiben die
  einfache, versionsunabhängige Rückfallebene. **Behalten Sie beide.**

---

## 2. Wie PITR funktioniert (in einem Absatz)

PostgreSQL schreibt jede Änderung zuerst ins **Write-Ahead-Log (WAL)**. Wenn man
(a) einmalig eine **Basissicherung** des Datenverzeichnisses zieht und danach
(b) **jedes** volle WAL-Segment fortlaufend in ein Archiv kopiert, kann man im
Ernstfall die Basissicherung zurückspielen und die WAL-Segmente bis zu einem
**gewünschten Zeitpunkt** erneut abspielen lassen. So landet man exakt auf dem
Stand „kurz vor dem Missgeschick" statt nur auf der letzten Nachtsicherung.

---

## 3. Voraussetzungen

- Ein **getrennter, dauerhafter Speicher** für das WAL-Archiv (eigenes Volume,
  idealerweise auf anderer Platte/anderem Host als die DB-Daten).
- Platz für **Basissicherungen** (jeweils etwa so groß wie die Datenbank).
- **Off-Site-Kopie** von WAL-Archiv **und** Basissicherungen – lokal allein
  nützt bei einem Totalausfall nichts.
- Ein **Neustart** der Datenbank (Aktivieren von `archive_mode` verlangt ihn).

---

## 4. WAL-Archivierung aktivieren (gebündelte PostgreSQL)

Die Archivierung braucht zwei Ergänzungen am `postgres`-Dienst: ein
Archiv-Volume und die Archiv-Einstellungen. **Tragen Sie sie nicht in
`deploy/docker-compose.full.yml` ein** – jedes Update ersetzt diese Datei, und
die Archivierung wäre danach ohne Meldung abgeschaltet. Legen Sie stattdessen
eine **eigene Zusatzdatei** `deploy/docker-compose.pitr.yml` an. Sie gehört
nicht zum Repository und übersteht jedes Update; Compose legt sie über die
mitgelieferte Datei und ergänzt nur, was darin steht (Konto und Passwort der
Datenbank kommen weiter aus `deploy/.env`):

```yaml
# deploy/docker-compose.pitr.yml -- eigene Zusatzdatei für die WAL-Archivierung
services:
  postgres:
    command:
      - postgres
      - -c
      - wal_level=replica
      - -c
      - archive_mode=on
      # Archiviert ein WAL-Segment nur, wenn es im Archiv noch nicht existiert
      # (idempotent) und meldet Erfolg per Exit-Code 0 -- Bedingung für PITR:
      - -c
      - archive_command=test ! -f /wal-archive/%f && cp %p /wal-archive/%f
      # Erzwingt spätestens alle 5 Minuten einen WAL-Wechsel -> begrenzt den
      # maximalen Datenverlust auch bei wenig Verkehr auf ~5 min:
      - -c
      - archive_timeout=300
    volumes:
      - procworks_wal_archive:/wal-archive

volumes:
  procworks_wal_archive:          # dauerhaftes WAL-Archiv
```

**Ab jetzt gehört die Zusatzdatei zu jedem `docker compose`-Aufruf, der die
Datenbank startet oder neu erzeugt** – auch beim Update und bei jedem späteren
`up -d`: also stets `-f deploy/docker-compose.full.yml -f
deploy/docker-compose.pitr.yml` statt nur der ersten Datei. Fehlt sie bei
einem solchen Aufruf, läuft die Datenbank ohne Archivierung weiter. Die
Befehle dieser Anleitung nennen deshalb immer beide Dateien; in den übrigen
Anleitungen (Update, Stoppen/Starten) ergänzen Sie die zweite Angabe selbst.

Neu starten und prüfen, dass die Archivierung greift:

```bash
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml up -d postgres
# Einmalig: das neue Archiv-Volume dem Datenbankkonto übergeben. Docker legt
# es für root an; ohne diesen Schritt kann die Datenbank nichts archivieren.
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml exec -T postgres \
  chown postgres:postgres /wal-archive
# Ist die Archivierung an? (erwartet: on)
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml exec -T postgres \
  psql -U process -d procworks -Atc "SHOW archive_mode;"
# WAL-Wechsel erzwingen und Archiv ansehen:
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml exec -T postgres \
  psql -U process -d procworks -c "SELECT pg_switch_wal();"
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml exec postgres ls -1 /wal-archive
```

> **Nach jedem Update prüfen:** `SHOW archive_mode;` muss weiter `on` melden.
> Meldet es `off`, wurde die Datenbank ohne die Zusatzdatei gestartet – den
> `up -d`-Befehl oben wiederholen und eine neue Basissicherung ziehen
> (Abschnitt 5), denn die Kette der archivierten Segmente hat dann eine Lücke.

> Erscheinen im Archiv Dateien mit 24-stelligen Hex-Namen, etwa
> `000000010000000000000001`, läuft die Archivierung.
> Bleibt es leer, fehlt meist der `chown`-Schritt oben (im Log der Datenbank
> steht dann „Permission denied“), oder das `archive_command` stimmt nicht.
> `SELECT * FROM pg_stat_archiver;` zeigt Fehlerzähler.

---

## 5. Basissicherung ziehen

Die Basissicherung ist der Ausgangspunkt, ab dem WAL abgespielt wird. Ziehen Sie
sie **nach** dem Aktivieren der Archivierung und danach in regelmäßigem Abstand
(z. B. wöchentlich), damit die Wiederherstellung nicht das gesamte WAL seit
Tag 1 abspielen muss:

```bash
docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml exec -T postgres \
  pg_basebackup -U process -D /wal-archive/base-$(date -u +%Y%m%dT%H%M) \
  -Ft -z -Xs -P
```

- `-Ft -z` → komprimiertes Tar. `-Xs` → nötiges WAL wird mitgestreamt, die
  Basissicherung ist für sich konsistent.
- Legen Sie Basissicherung **und** WAL-Archiv **off-site** ab, mit einem
  eigenen Kopierschritt auf `/wal-archive` (`BACKUP_SYNC_CMD` läuft im
  Sicherungsdienst, der dieses Volume nicht sieht).
- **Beide liegen unverschlüsselt im Volume.** `BACKUP_PASSPHRASE` gilt nur für
  die täglichen Sicherungen des Sicherungsdienstes, nicht für dieses Archiv.
  Es enthält alle Daten der Anwendung: Zugriff auf den Server beschränken und
  Kopien außer Haus nur verschlüsselt übertragen und ablegen (oder ein
  Werkzeug wie **pgBackRest** nutzen, das selbst verschlüsselt).

> **Aufräumen:** Alte WAL-Segmente, die **vor** der ältesten noch benötigten
> Basissicherung liegen, können gelöscht werden (sonst wächst das Archiv
> unbegrenzt). Werkzeuge wie `pg_archivecleanup` oder ein ausgereiftes
> Backup-Tool (**pgBackRest**, **Barman**) automatisieren Basissicherung,
> Archivierung und Aufräumen – für den Dauerbetrieb empfohlen.

---

## 6. Wiederherstellung auf einen Zeitpunkt

> Wie jeder Restore: **erst die API stilllegen** (`docker compose stop api web`),
> damit niemand schreibt. Üben Sie diesen Ablauf vorab.

1. **Datenbank stoppen** und das (defekte) Datenverzeichnis beiseitelegen:
   ```bash
   docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml stop postgres
   ```
2. **Basissicherung** in ein leeres Datenverzeichnis auspacken (die jüngste, die
   **vor** dem Zielzeitpunkt liegt).
3. **Recovery konfigurieren** im ausgepackten Datenverzeichnis:
   - `restore_command` setzen (holt WAL-Segmente aus dem Archiv):
     ```
     restore_command = 'cp /wal-archive/%f %p'
     ```
   - Zielzeitpunkt wählen (weglassen = bis zum Ende des Archivs abspielen):
     ```
     recovery_target_time = '2026-07-08 09:41:00+00'
     recovery_target_action = 'promote'
     ```
     Diese Zeilen kommen in `postgresql.auto.conf`.
   - Eine **leere** Datei `recovery.signal` im Datenverzeichnis anlegen – sie
     schaltet PostgreSQL beim Start in den Wiederherstellungsmodus (ab PG 12;
     die früher genutzte `recovery.conf` gibt es nicht mehr).
4. **PostgreSQL starten.** Es spielt das WAL bis zum Ziel ab, promotet und
   entfernt `recovery.signal` selbst. Fortschritt im Log verfolgen:
   ```bash
   docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml up -d postgres
   docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml logs -f postgres
   ```
   Auf `recovery stopping before ... / archive recovery complete` achten.
5. **API/Web wieder starten** – der API-Start wendet nötige Migrationen an:
   ```bash
   docker compose -f deploy/docker-compose.full.yml -f deploy/docker-compose.pitr.yml up -d api web
   ```

> Prüfen Sie danach die Anwendung (Login, ein Prozess, eine laufende Instanz).
> Stimmt der Stand nicht, wählen Sie einen anderen `recovery_target_time` und
> beginnen bei Schritt 2 erneut aus der Basissicherung.

---

## 7. Betrieb & Überwachung

- **`pg_stat_archiver`** überwachen: `last_failed_wal`/`last_failed_time` müssen
  leer bleiben; `archived_count` sollte wachsen.
- **Speicher im Blick behalten:** WAL-Archiv und Basissicherungen wachsen; ohne
  Aufräumen läuft die Platte voll (und Archivierungsfehler können Schreibvorgänge
  in der DB blockieren, wenn `archive_mode=on` und das Archiv nicht schreibbar
  ist).
- **Major-Upgrade:** Physische Sicherungen sind an die PostgreSQL-Major-Version
  gebunden. Nach einem Major-Upgrade eine **neue** Basissicherung ziehen; alte
  WAL/Basissicherungen sind dann nicht mehr einspielbar.
- **Kubernetes:** Im Helm-Chart wird die DB extern bereitgestellt; PITR
  konfiguriert man dort am Datenbank-Cluster selbst (oder nutzt pgBackRest/Barman
  bzw. den Managed-Dienst) – nicht über das Chart.

---

## 8. Kurz-Checkliste

- [ ] `archive_mode=on` + `archive_command` in der eigenen Zusatzdatei gesetzt, DB neu gestartet
- [ ] Zusatzdatei bei **jedem** `docker compose`-Aufruf dabei (auch beim Update); `SHOW archive_mode;` meldet `on`
- [ ] Archiv-Volume einmalig dem Datenbankkonto übergeben (`chown postgres:postgres /wal-archive`)
- [ ] Archiv füllt sich (`ls /wal-archive`, `pg_stat_archiver`)
- [ ] Regelmäßige **Basissicherung** eingerichtet
- [ ] WAL-Archiv **und** Basissicherungen **off-site**
- [ ] Aufräumen alter WAL/Basissicherungen geregelt
- [ ] Eine **PITR-Wiederherstellung** in einer Testumgebung geübt
- [ ] Tägliche logische Sicherung (Stufe 1) **zusätzlich** weiterhin aktiv
