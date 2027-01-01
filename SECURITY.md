# Richtlinie zur Meldung von Sicherheitslücken

Die Sicherheit von ProcWorks ist uns wichtig. Danke, dass du Schwachstellen
verantwortungsvoll offenlegst.

## Unterstützte Versionen

Korrekturen erscheinen ausschließlich als **neue Version**. Unterstützt wird die
jeweils aktuelle Version auf
[procworks-release](https://github.com/tobiasHaecker/procworks-release/releases/latest);
ältere Versionen erhalten keine Korrekturen und dürfen nicht mehr installiert
werden.

| Version | Unterstützt |
| ------- | ----------- |
| aktuelle Version | ja |
| ältere Versionen | nein – bitte aktualisieren |

## Eine Schwachstelle melden

**Bitte melde Sicherheitslücken nicht über öffentliche GitHub-Issues.**

Nutze stattdessen einen der folgenden vertraulichen Kanäle:

- Bevorzugt: **GitHub Security Advisories** über den Reiter *Security* →
  *Report a vulnerability* von
  [procworks-release](https://github.com/tobiasHaecker/procworks-release/security).
- Alternativ: per E-Mail an `kontakt@procworks.de`.

Bitte gib so viele Details wie möglich an:

- betroffene Komponente/Datei und Version bzw. Commit,
- eine Beschreibung der Schwachstelle und ihrer Auswirkung,
- eine Schritt-für-Schritt-Anleitung zur Reproduktion (Proof of Concept),
- mögliche Gegenmaßnahmen, falls bekannt.

## Ablauf

1. **Eingangsbestätigung** innerhalb von 72 Stunden.
2. **Bewertung & Triage**: Wir prüfen den Bericht und melden uns mit einer
   ersten Einschätzung zurück.
3. **Behebung**: Wir entwickeln einen Fix und koordinieren mit dir einen
   Zeitpunkt für die Offenlegung.
4. **Veröffentlichung**: Nach dem Fix wird die Schwachstelle in den
   Release-Notes dokumentiert; auf Wunsch nennen wir dich als Finder.

Wir bitten um **Coordinated Disclosure**: Bitte veröffentliche Details erst,
nachdem ein Fix verfügbar ist.

## Sicherer Betrieb

Der mitgelieferte Stack ([deploy/docker-compose.full.yml](deploy/docker-compose.full.yml))
und das Helm-Chart (`deploy/helm`) starten mit Benutzer-Anmeldung und mit den
Rechten, die jeder Container braucht. Alle Einstellungen des Stacks stehen in
`deploy/.env` (Vorlage mit Erklärungen: [deploy/.env.example](deploy/.env.example));
unter Kubernetes in Ihren Values und Secrets. Vor dem produktiven Betrieb
erledigt der Betreiber diese Punkte:

- **HTTPS einschalten.** Ohne Angabe antwortet der Stack auf Port 80
  unverschlüsselt – nur für den Test am eigenen Rechner. Mit einem Domainnamen
  in `SITE_ADDRESS` holt der Webserver selbst ein Zertifikat; steht ein eigener
  Proxy davor, endet HTTPS dort. Unter Kubernetes: `ingress.tls`.
- **Eigenes Datenbank-Passwort setzen** (`PROCWORKS_DB_PASSWORD`). Der Standard
  ist öffentlich bekannt. Vor dem ersten Start genügt der Eintrag; auf einer
  bestehenden Installation wird es zuerst in der Datenbank geändert
  ([Installationsanleitung](docs/Windows-Server-Setup.md), „Datenbank-Passwort
  ändern“).
- **Sicherungen verschlüsseln** (`BACKUP_PASSPHRASE`), sobald sie den Server
  verlassen, und die Passphrase getrennt aufbewahren
  ([Betriebs-Backup-Leitfaden](docs/Betriebs-Backup-Leitfaden.md)).
- **Verbindungsziele der Oberfläche begrenzen** (`CSP_CONNECT_SRC`): bei der
  Anmeldung mit Passwort auf den eigenen Server (`self`), beim Firmen-Login
  zusätzlich auf den Anmeldedienst
  ([Installationsanleitung](docs/Windows-Server-Setup.md), Abschnitt 5.4).
- **Aktuell bleiben.** Jede Korrektur steht nur in der neuen Version.

### Anmeldung

Die Anmeldeart wählt `PROCWORKS_AUTH`. Mit einem unbekannten Wert startet der
Server nicht.

- **`password`** – Standard des Stacks und des Helm-Charts: Benutzer mit
  Passwort. Passwörter liegen nur als gesalzener Hash (`scrypt`) vor, getrennt
  von den Prozessmodellen. Neue Benutzer erhalten ein zufälliges
  Initialpasswort, das sie bei der ersten Anmeldung ändern müssen (mindestens 8
  und höchstens 1024 Zeichen, ungleich dem alten). Eine Anmeldung ist ein zufälliges Token,
  gespeichert nur als SHA-256-Digest. Mit der Datenbank bleiben Anmeldungen
  über einen Neustart hinweg gültig; ein zurückgesetztes Passwort, ein
  gelöschter Benutzer und eine Wiederherstellung der Datenbank beenden sie,
  spätestens der Ablauf nach `PROCWORKS_SESSION_TTL_MINUTES` (Standard
  12 Stunden).
- **`jwt`** – Firmen-Login über Ihren Identitätsdienst
  (`PROCWORKS_JWT_*`-Einstellungen). Ein gemeinsames HS256-Geheimnis braucht
  mindestens 32 Zeichen.
- **`token`** – reiner Betrieb mit Maschinen-Tokens, ohne Anmeldung von
  Personen (`PROCWORKS_TOKENS` bzw. `PROCWORKS_TOKENS_JSON`). Für
  Installationen, in denen Personen arbeiten, ist diese Art nicht gedacht.
- **`open`** – keine Anmeldung, jeder Aufruf hat alle Rechte. Das gilt auch,
  wenn der Server ohne den Stack und ohne `PROCWORKS_AUTH` gestartet wird. Nur
  für die Entwicklung am eigenen Rechner, nie im Netz erreichbar.

**Erster Administrator:** Ohne Angabe legt der Server beim ersten Start ein
Konto `admin` an und schreibt dessen Einmal-Passwort **einmalig** in sein Log
(`docker compose -f deploy/docker-compose.full.yml logs api`) – dort ablesen
und sofort ändern. Mit `PROCWORKS_ADMIN_LOGIN` und `PROCWORKS_ADMIN_PASSWORD`
legen Sie es selbst fest; behandeln Sie beide wie ein Geheimnis und entfernen
Sie sie nach der ersten Anmeldung.

**Angebundene Programme** erhalten eigene Maschinen-Tokens
(`PROCWORKS_TOKENS_JSON`). Neben der Anmeldung mit Passwort gelten nur Tokens
mit genau der Rolle `integration`; ein Token vertritt nie eine Person oder
einen Administrator. Der Server hält Tokens nur als SHA-256-Digest; die Datei,
in der Sie sie eintragen, gehört nicht in ein Repository und sollte nur für den
Betreiber lesbar sein.

**Handelnde Person:** Wer einen Schritt erledigt, ergibt sich bei einer
persönlichen Anmeldung immer aus dieser Anmeldung, nie aus einer Angabe in der
Anfrage. Ob die Person den Schritt erledigen darf, prüft zusätzlich die
Bearbeiterregel des Modells.

### Zugriff aus anderen Webanwendungen (CORS)

Die mitgelieferte Oberfläche braucht keine Freigabe. `PROCWORKS_CORS_ORIGINS`
(durch Komma getrennt) beschränkt, welche **anderen** Webanwendungen die API
aus dem Browser aufrufen dürfen. Ohne Angabe ist das jede; Zugriff auf Daten
gibt es trotzdem nur mit einem gültigen Token. Nennen Sie für den Betrieb die
tatsächlich genutzten Adressen – oder die eigene Adresse der Installation,
wenn keine andere Anwendung zugreift.

## Haftungsausschluss

Diese Sicherheitsrichtlinie beschreibt Schutzmaßnahmen und Meldewege, begründet
aber **keine** Gewährleistung und **keine** Haftung. ProcWorks wird **„wie
besehen", ohne jede Gewährleistung und ohne jede Haftung** bereitgestellt;
Inbetriebnahme und Betrieb erfolgen ausschließlich auf eigenes Risiko und in
eigener Verantwortung. Im größtmöglichen gesetzlich zulässigen Umfang
übernehmen wir keine Haftung für Schäden an Servern, Hardware, Betriebssystemen,
paralleler oder Drittsoftware, Netzwerken oder Infrastruktur (Inbetriebnahme)
noch für Verlust, Beschädigung oder Offenlegung von Daten oder fehlerhafte
Geschäftsprozesse (Nutzung) – auch nicht infolge von Sicherheitslücken,
Fehlkonfigurationen oder des Betriebs im offenen Entwicklungsmodus. Die
Verantwortung für sichere Konfiguration, Backups und den Schutz der eigenen
Systeme liegt beim Betreiber. Vollständiger Text: [DISCLAIMER.md](DISCLAIMER.md).
