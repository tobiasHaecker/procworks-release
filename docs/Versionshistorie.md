# Versionshistorie

> **Bereitgestellt wird ausschließlich die aktuelle Version v1.35.0.**
> Alle älteren Versionen sind **veraltet**, dürfen nicht mehr installiert
> werden und können nicht mehr heruntergeladen werden; im Bereich „Releases“
> hat jede eine Seite mit diesem Hinweis. Sie enthalten Fehler, die in späteren Versionen
> behoben sind – welche, steht unten bei jeder Version. Wer eine ältere
> Version betreibt, aktualisiert bitte auf die aktuelle Version (siehe
> README, Abschnitt „Versionen und Updates“).

Je Version stehen hier Datum, Status und die **behobenen Fehler**. Neue
Funktionen und Änderungen beschreibt die Release-Seite der aktuellen Version.

## v1.35.0 (01.01.2027) – aktuell

### Behoben

**Sicherheit**

*Anmeldung und Sitzungen*

- Ohne Anmeldung läuft der Server nur noch, wenn `PROCWORKS_AUTH` gar nicht
  gesetzt ist oder ausdrücklich `open` nennt; er schreibt das bei jedem Start
  als Warnung ins Protokoll.
- Falsche Eingaben des aktuellen Passworts beim Passwortwechsel werden
  gebremst wie Fehlanmeldungen.
- Wer sein Passwort ändert, meldet damit alle anderen Sitzungen dieses Logins
  ab.
- Die Zahl gleichzeitiger Passwortprüfungen ist begrenzt; der übrige Betrieb
  läuft auch bei großem Andrang an der Anmeldung weiter.
- Der Speicherbedarf der Anmeldebremse ist begrenzt, und eine laufende Sperre
  bleibt bis zu ihrem Ende bestehen.
- Für Login-Namen und Passwörter gelten Obergrenzen, die der Server vor jeder
  weiteren Verarbeitung prüft.
- Login-Namen und Anfragepfade erscheinen in den Protokollen des Servers
  gekürzt, in Anführungszeichen und ohne Steuerzeichen.
- Fehlgeschlagene Anmeldungen stehen mit der Adresse des Absenders im
  Protokoll; ein unbekannter Login-Name wird dabei nicht wiederholt.
- Die Ablehnung einer falsch aufgebauten Anfrage wiederholt keine Passwörter.
- Der Firmen-Login verlangt für ein gemeinsames Geheimnis mindestens 32 Bytes.
- Der Firmen-Login ruft die Schlüssel des Anbieters nur noch in festen
  Mindestabständen ab; Anmeldungen mit bekannten Schlüsseln warten nie darauf.
- Die Schlüssel des Firmen-Logins kommen nur von einer Web-Adresse; eine
  Weiterleitung von `https` auf `http` wird nicht befolgt, und eine
  unverschlüsselte Adresse auf einem anderen Rechner ergibt eine Warnung.
- Ein Token des Firmen-Logins, das eine unbekannte Erweiterung verlangt
  (`crit`), wird abgelehnt.
- Die Beschreibung der Schnittstelle (`/openapi.json`) erhält bei aktiver
  Anmeldung nur, wer angemeldet ist und eine Rolle hat.
- Der Server übernimmt die Absenderadresse nur von den Proxys, die als
  vertrauenswürdig eingetragen sind; `CADDY_TRUSTED_PROXIES` gilt jetzt für
  Webserver und Server gemeinsam.

*Rechte und Nachvollziehbarkeit*

- Automatische Schritte bedienen nur noch angebundene Systeme mit Dienst-Token
  sowie Modellierer und Administratoren.
- Eine einzelne externe Aufgabe liest nur, wer ihren Vorgang lesen darf.
- Bearbeiter stellen einen Vorgang nur auf die angebotene neuere Version um;
  jeder andere Wechsel ist Modellierern und Administratoren mit Begründung
  vorbehalten, und der Verlauf nennt Richtung und Anlass.
- Für Startwerte einer Migration gelten dieselben Rechte und Prüfregeln wie
  für jede Datenkorrektur; jeder gesetzte Wert steht mit Person und Anlass im
  Verlauf.
- Die Einträge einer Auswahlliste gelten auch für Werte, die über die
  Schnittstelle kommen.
- Die Prüfregeln einer Eingabemaske gelten für Personen in jedem Schritt, der
  das Datenelement schreibt.
- Wer eine fremde Übernahme löst, steht mit dem bisherigen Inhaber im Verlauf.
- Handeln in Vertretung steht mit dem Vermerk „in Vertretung für …“ im
  Verlauf.
- Abwesenheiten, Änderungen an Vertretung, Leitung, Rollen und Abteilungen
  sowie das Anlegen, Löschen und Zurücksetzen von Logins stehen im
  Audit-Protokoll – lesbar nur für die, die den Gegenstand selbst lesen
  dürfen.
- Die Freigabe eines Modells und der Beginn einer neuen Version stehen im
  Audit-Protokoll.
- Ein Zurücksetzen der Installation hinterlässt einen Nachweis im neuen
  Audit-Protokoll: wer es ausgelöst hat, was entfernt wurde und wo das vorige
  Protokoll endete.
- Zurücklegen und Wiederanlauf verschieben weder Fälligkeit noch Eskalation
  einer Aufgabe.
- Jeder Eintrag im Audit-Protokoll ist eindeutig geschrieben; die Prüfung
  nennt ältere Einträge, für die das nicht gilt.
- Die Lizenzuhr richtet sich nur nach der Serverzeit und nach Lizenzen mit
  geprüfter Signatur; den Abgleich stoßen nur Administratoren an, das Abholen
  eines gekauften Pakets nur Modellierer und Administratoren.

*Eingaben und Auslastung*

- Anfragen sind in Größe und Schachtelungstiefe begrenzt; was darüber liegt,
  lehnt der Server ab, bevor er es verarbeitet.
- Der mitgelieferte Webserver wendet dieselbe Größengrenze an.
- Adresse und Kopfzeilen einer Anfrage sind in der Größe begrenzt.
- Der Speicherbedarf gleichzeitiger großer Anfragen ist im Ganzen begrenzt;
  die gewöhnliche Bedienung ist davon nie betroffen.
- Eine große Anfrage muss in begrenzter Zeit vollständig eintreffen und hält
  andere nicht auf.
- Langsame Empfänger von Webhooks und E-Mails halten andere große Anfragen
  nicht auf.
- Eine Aktion läuft erst, wenn ihre Anfrage vollständig angekommen ist.
- Die Prüfungen einer Anfrage gelten unabhängig davon, wie ihr Inhaltstyp
  angegeben ist.
- Die Antwort auf eine falsch aufgebaute Anfrage bleibt klein.
- Eine Ablehnung mit sehr vielen Befunden bleibt in Umfang und Speicherbedarf
  begrenzt.
- Modelle wachsen auch beim Bearbeiten nur bis zu einer festen Größe.
- Die Prüfung sehr langer Modelle braucht nur noch wenig Arbeitsspeicher.
- Stark verschachtelte und unstrukturierte Modelle werden schnell geprüft.
- Der Soll-Ist-Vergleich großer Modelle braucht nur noch wenig
  Arbeitsspeicher.
- Vorgänge sehr großer oder verschachtelter Modelle starten und laufen ohne
  lange Wartezeiten.
- Die Zahl gleichzeitig rechnender Simulationen ist begrenzt.
- Der Aufwand des BPMN-Imports ist je Datei begrenzt.
- Der BPMN-Import bleibt auch bei stark verflochtenen Abläufen schnell.
- Bearbeiterregeln mit sehr vielen Teilregeln belasten den Arbeitsspeicher
  nicht mehr.
- Die Bedingung eines Folgeprozesses wird in festen Grenzen ausgewertet; eine
  nicht auswertbare Bedingung ergibt eine verständliche Ablehnung.
- Der Rechenaufwand einer einzelnen Bedingung ist begrenzt.
- Der Rechenaufwand aller Bedingungen eines Starts oder Abschlusses ist
  zusammen begrenzt.
- Der BPMN-Import nimmt keine Dateien mit Dokumenttyp-Angabe an.
- Kennungen von außen folgen einem festen Profil, beim Anlegen wie im
  BPMN-Import.
- Verweise in der Organisation eines Modells führen nie ins Leere, auch nach
  einem Import nicht.
- Eine importierte Organisation gehört immer nur dem importierten Modell.
- Modelle bleiben unabhängig von den Namen ihrer Kennungen in der ganzen
  Oberfläche bedienbar.
- Die Oberfläche setzt Texte ausnahmslos als Text ein.
- E-Mail-Vorlagen setzen die Werte von Datenelementen unverändert ein.
- Leseanfragen an angebundene Systeme und an das Audit-Protokoll lesen nur,
  was sie zeigen, und ein Worker erhält je Abruf eine begrenzte Zahl an
  Aufgaben.
- Ausdrücke in Eingabemasken unterliegen strengeren Grenzen; ein unlesbares
  Muster ergibt eine Meldung statt eines Serverfehlers.

*Webhooks, angebundene Systeme und E-Mail*

- Als Signatur-Geheimnis eines Webhooks oder Push-Ziels dienen nur noch dafür
  vorgesehene Umgebungsvariablen, nie eine Einstellung des Servers; der
  Probelauf zeigt keine echte Signatur mehr.
- Ein Webhook oder Push-Ziel, dessen Signatur-Geheimnis im Server fehlt, wird
  im Protokoll genannt.
- Die Zielprüfung für Webhooks erkennt interne Adressen in jeder
  IPv6-Schreibweise.
- Mit `PROCWORKS_EGRESS_DENY` löst die Installation keinen Servernamen mehr
  auf, auch nicht im Probelauf; ein Ziel mit Servernamen erscheint dort als
  „nicht beurteilt“.
- Ein unlesbarer Wert in `PROCWORKS_EGRESS_DENY` sperrt ausgehende
  Zustellungen, statt sie offen zu lassen.
- Eine nicht lesbare Zieladresse wird mit einer verständlichen Meldung
  abgelehnt (`WH.unreadable-address`).
- Die eigenen Tabellen von ProcWorks sind über keinen Connector erreichbar
  (`DAL.own-table`).
- Der OData-Connector sendet nur an das eingetragene System; Weiterleitungen
  auf andere Adressen befolgt er nicht.
- Der OData-Connector setzt Schlüssel aus Vorgangsdaten immer nur als
  Schlüssel ein.
- Fehlermeldungen des OData-Connectors nennen weder die Adresse des
  angebundenen Systems noch dessen internen Fehlertext.
- Unvollständige oder unlesbare Antworten angebundener Systeme ergeben eine
  Begründung statt eines Serverfehlers und gelten nie als gültiges Ergebnis.
- Benachrichtigungen und Zugangsdaten gehen nur noch an einen Mailserver,
  dessen Zertifikat gültig ist und zum eingetragenen Namen passt.

*Auslieferung, Betrieb und Datensicherung*

- Oberfläche und Schnittstelle haben getrennte Adressen: Unter `/api`
  antwortet nur noch die Schnittstelle.
- Jede Antwort trägt die Schutz-Kopfzeilen, auch Fehlerantworten.
- Auch ein API-Server, der die Oberfläche selbst ausliefert, sendet diese
  Kopfzeilen mit jeder Antwort.
- Im HTTPS-Betrieb merken sich Browser, die Adresse nur noch verschlüsselt
  aufzurufen; die Anleitungen nennen HTTPS als Betriebsweg direkt beim
  Startbefehl.
- Einstellungen in `deploy/.env` überstehen jedes Update – auch
  Datenbank-Passwort, HTTPS-Adresse und Passphrase der Datensicherung; der
  Schnellstart vergibt ein zufälliges Datenbank-Passwort.
- Die mitgelieferte Entwicklungs-Datenbank ist nur noch am eigenen Rechner
  erreichbar.
- `deploy/.env` ist nach einer Neuinstallation nur für den Betreiber lesbar;
  der Selbsttest weist auf eine offene Datei hin.
- Meldungen beim Start und bei Datenbankfehlern nennen Einstellung, Stelle und
  Grund, aber weder eingetragene Zugangsdaten noch gesendete Werte.
- Selbsttest und Sicherung geben keine Zugangsdaten aus.
- Ein unlesbarer Lizenzschlüssel wird im Protokoll gemeldet.
- Die Container des Stacks laufen nur mit den Rechten, die sie brauchen;
  Server und Webserver haben ein nur lesbares Dateisystem.
- Die Liste der Sicherungen kann der Server nicht verändern.
- Die Protokolle der Container sind in der Größe begrenzt.
- Unter Kubernetes laufen alle Pods mit eingeschränkten Rechten, nur lesbarem
  Dateisystem und ohne Token des Dienstkontos.
- Der mitgelieferte Webserver enthält aktualisierte Fassungen zweier
  eingebauter Bibliotheken, in denen je eine Sicherheitslücke behoben ist.
- Zwei Hilfspakete im API-Image sind auf eine Fassung ohne bekannte
  Sicherheitslücke gehoben; ProcWorks nutzt die betroffenen Funktionen nicht.
- Das Image der Datensicherung enthält die Sicherheitsupdates seines
  Betriebssystems.
- Eine verschlüsselte Sicherung liegt zu keinem Zeitpunkt lesbar im
  Sicherungsordner.
- Eine Wiederherstellung hinterlässt keine entschlüsselte Zwischendatei, auch
  nicht nach einem Abbruch.
- Fehlt eine früher gesetzte Passphrase, meldet das Protokoll bei jeder
  Sicherung, dass unverschlüsselt gesichert wird.
- Von Hand ausgelöste Sicherungen haben eine eigene Aufbewahrung und
  verdrängen keine Tagessicherung mehr.
- Unter Kubernetes verbindet sich die Sicherung mit derselben Verschlüsselung
  und Zertifikatsprüfung zur Datenbank wie der Server.
- Der PITR-Leitfaden sagt, dass Basissicherung und WAL-Archiv unverschlüsselt
  sind und wie das Archiv zu schützen ist.

**Betrieb und Datensicherung**

- Der Firmen-Login über die Schlüsseladresse des Anbieters
  (`PROCWORKS_JWT_JWKS_URL`) startete mit dem ausgelieferten Image nicht.
- Mit einer nie ladbaren Schlüsseladresse startete der Server, lehnte jede
  Anmeldung ab und nannte keinen Grund im Protokoll.
- Ein Datenbank-Passwort mit Sonderzeichen konnte die Migration beim Start
  abbrechen lassen.
- Unter Kubernetes scheiterte die Sicherung an einem Datenbank-Passwort mit
  Sonderzeichen.
- Das Alarmziel der Datensicherung (`BACKUP_ALERT_WEBHOOK`) erhielt nie eine
  Nachricht.
- Auf eine gescheiterte Kopie außer Haus folgte eine Erfolgsmeldung.
- Scheiterte eine verschlüsselte Sicherung, etwa an einem vollen Datenträger,
  fehlten Grund und Alarm.
- Antwortete die Datenbank nicht, warteten Sicherung und Selbsttest ohne
  Meldung und ohne Ende.
- Ein Tippfehler in der Aufbewahrung (`BACKUP_KEEP_*`) löschte
  Tagessicherungen, und der Lauf meldete Erfolg.
- Fehlte Platz für temporäre Dateien, konnte die Aufbewahrung alle Sicherungen
  löschen.
- Ein unbrauchbarer Zeitplan (`BACKUP_CRON`) ließ die geplante Sicherung ohne
  Hinweis ausfallen.
- Nach einem harten Abbruch galt eine unvollständige Sicherung als die letzte;
  Wiederherstellen und Prüfen der letzten Sicherung scheiterten daran.
- Eine Sicherung mit beschädigter Begleitdatei galt als neueste und konnte
  eine gute ältere verdrängen.
- `restore.sh` nannte bei fehlender Verbindung zur Datenbank einen falschen
  Grund.
- `verify.sh` nannte keinen Grund, wenn in der Sicherung eine Tabelle fehlte.
- Ein Fehler nach einer fertigen Sicherung wurde als gescheiterte Sicherung
  gemeldet.
- Ein nicht kodiertes `@` in der Datenbank-Adresse der Sicherung fiel nicht
  auf; jetzt nennt die Meldung die richtige Schreibweise (`%40`).
- Endete ein Lauf beim Stoppen des Sicherungsdienstes nicht rechtzeitig, stand
  das nicht im Protokoll.
- Das Protokoll übernahm den Antworttext eines ablehnenden Alarmziels; jetzt
  steht dort nur der Statuscode.
- Fehlte den Sicherungsskripten ihre gemeinsame Datei, nannte das Protokoll
  den Grund nicht.
- Der Selbsttest endete mit „NICHT bestanden“, sobald der Administrator sein
  Einmal-Passwort geändert hatte.
- Der Selbsttest hielt eine Umleitung oder fremde Seite für eine richtige
  Antwort und scheiterte bei HTTPS oder anderen Ports.
- Ein Passwort in `deploy/.env`, das Docker wegen eines Sonderzeichens nur
  teilweise übernimmt, fiel nicht auf; der Selbsttest nennt jetzt Einstellung
  und Zeile.
- Mit SQLite: Dauerte eine Änderung länger als fünf Sekunden, erhielten andere
  Schreibende `503`, obwohl die Datenbank erreichbar war.
- Mit SQLite: Gleichzeitige Zurücksetzungen und Starts konnten ein
  unvollständiges Protokoll oder einen Vorgang ohne Modell hinterlassen.
- Mit SQLite und im Speicherbetrieb hielt eine laufende Simulation jedes
  Speichern auf.
- Mit SQLite antworteten Kennzahlen und Soll-Ist-Vergleich mit einem
  Serverfehler, sobald ein Schritt abgeschlossen war.

**Modellierung und Ausführung**

- Der Schritt direkt hinter einem Teilprozess hatte keine Frist, keine
  Eskalation, keine E-Mail „Schritt ist bereit“ und keine Wartezeit in den
  Auswertungen; am Ende einer Schleifenrunde galt noch die Frist der vorigen
  Runde.
- Wurde ein Vorgang ad hoc geändert, während sein Teilprozess lief, konnte
  dessen letzter Abschluss mit einem Serverfehler scheitern, und beide
  Vorgänge blieben stehen.
- Ein direkt hinter einem laufenden Teilprozess ad hoc eingefügter Schritt
  wurde still übergangen.
- Eine Vertretung oder Leitung, die nach einer Ad-hoc-Änderung eingetragen
  wurde, galt für den geänderten Vorgang nicht.
- Ließ sich beim Start oder Abschluss die Bedingung eines Folgeprozesses nicht
  auswerten, blieb trotz der Absage ein angefangener Vorgang ohne Verlauf
  gespeichert.
- Aus demselben Grund konnte ein Vorgang als abgeschlossen dastehen – ohne
  Abschluss im Verlauf und ohne Folgeprozess.
- Verließ ein Vorgang eine Schleife, weil ihre Höchstzahl an Durchläufen
  erreicht war, war das im Verlauf nicht von einem gewöhnlichen Ende der
  Schleife zu unterscheiden.
- Lag eine Schleife in einer anderen, zählte die innere ihre Durchläufe über
  den ganzen Vorgang statt je Runde der äußeren. Ihre Höchstzahl war deshalb
  in späteren Runden der äußeren Schleife zu früh erreicht; jetzt gilt sie in
  jeder Runde der äußeren Schleife neu.
- Die Simulation nannte einen Ablauf auch dann endlos und riet zu einer
  Höchstzahl, wenn jede Schleife des Modells bereits eine hatte. Jetzt sagt
  sie in diesem Fall, dass der Ablauf erst mit den Höchstzahlen endet.
- Brach die Simulation wegen zu vieler Wiederholungen ab, zeigte sie
  trotzdem eine erwartete Dauer, die nicht stimmte. Jetzt zeigt sie dann
  keine.
- Ein abgelehnter Abschluss eines Workers hatte seine Werte bereits in das
  angebundene System geschrieben.
- Ein automatischer Schritt ließ sich freigeben, obwohl eine Pflichtangabe
  seines Dienstes nicht auf jedem Weg gesetzt war; das angebundene System
  erhielt dann keinen Wert (jetzt Befund `A3.input-unsupplied`).
- Eine Sammelmigration, die denselben Vorgang mehrfach nannte, scheiterte oder
  meldete ein falsches Ergebnis.
- Das Umhängen einer Abteilung an einem freigegebenen Modell stand nicht im
  Protokoll.
- Ein beschädigtes Modell mit einer Verbindung zu einem nicht vorhandenen
  Schritt konnte als korrekt gelten (jetzt Befund `K1.dangling-edge`).
- Eine „außer“-Regel ohne Teilregeln führte in Eskalationsstufen und bei
  Schritten mit E-Mail-Benachrichtigung zu einem Serverfehler.
- Eine übergroße Höchstzahl an Schleifendurchläufen führte zusammen mit einem
  Termin zu einem Serverfehler.
- Die Reihenfolge von Befunden konnte sich nach einem Neustart ändern.

**BPMN-Import und -Export**

- Der Import übernahm überkreuzte Schleifen als ineinander liegende; der
  Vorgang sprang dann an eine andere Stelle zurück als gezeichnet.
- Angaben zum Ablauf, die ProcWorks nicht abbildet, entfielen beim Import ohne
  Hinweis; es entstand ein anderer Ablauf als gezeichnet.
- Von zwei Schritten oder Datenelementen mit derselben Kennung blieb nur das
  letzte übrig, und eine unlesbare Warte-Beziehung fehlte ohne Hinweis.
- Einige selbst exportierte Modelle mit Schleifen ließen sich nicht wieder
  importieren.
- Die Wertschöpfungs-Klasse der Schritte ging beim Export verloren.
- Beschädigte ProcWorks-Zusatzdaten in einer Datei konnten einen Serverfehler
  auslösen.
- Der Import-Dialog schickte nach einer Korrektur der Datei noch einmal den
  alten Inhalt ab.

**Schnittstelle und Zustellung**

- Webhook-, Push- und OData-Adressen mit Leerzeichen oder Umlauten wurden
  angenommen, aber nie erreicht.
- Endete der Pfad einer Zieladresse auf `;…`, ging dieser Teil bei der
  Zustellung verloren.
- Eine unbrauchbare OData-Adresse ergab `502` ohne Code statt `422` mit
  Begründung.
- Eine geteilte Organisation ohne oder mit zu langem Namen führte zu einem
  Serverfehler.
- Logins, deren Name einen Schrägstrich enthielt oder nur aus Punkten bestand,
  ließen sich weder zurücksetzen noch löschen.
- Ein Schrägstrich am Ende einer Adresse führte hinter dem mitgelieferten
  Webserver auf eine falsche Adresse.
- Lieferte der API-Server die Oberfläche selbst aus, leitete er einen Ordner
  ohne Schrägstrich auf eine unverschlüsselte Adresse um.
- Lieferte der API-Server die Oberfläche selbst aus, endeten Aufrufe mit
  Kennungen in nicht lateinischer Schrift mit einem Serverfehler.

**Oberfläche und Bedienung**

- „Passwort ändern“ ließ sich nicht abbrechen; blieb eine klare Antwort des
  Servers aus, war nicht erkennbar, ob das neue Passwort gilt.
- Ein zweites Drücken von Enter schickte eine laufende Anmeldung doppelt ab.
- Eine verspätete Antwort konnte die nächste Person am selben Browser
  abmelden.
- Nach einem Wechsel der Anmeldung konnten Name, Rolle, Menü oder Meldungen
  der vorigen Person erscheinen.
- Unter der Anmeldemaske blieben nach dem Abmelden Modellnamen und Angaben zur
  Person in der Seite stehen.
- Ein zweites Drücken von „Abmelden“ konnte die nächste Person abmelden; das
  Abmelden in einem Tab vergaß die Anmeldung eines anderen.
- Wurde die Seite beim Abmelden sofort verlassen, konnte die Sitzung am Server
  bis zu ihrem Ablauf weiterlaufen.
- Bei einem kurzen Ausfall erschien eine leere Anmeldemaske oder eine leere
  Seite ohne Hinweis.
- In der Demo meldete sich nach dem Abmelden von selbst wieder jemand an.
- Nach der Migration eines geöffneten Vorgangs zeigte das Monitoring bei
  anderen Vorgängen „Server nicht erreichbar“.
- Beim Wechsel zwischen Vorgängen galten Knöpfe im Monitoring schon dem neuen,
  während noch das vorige Detail zu sehen war.
- Die Modellauswahl in der Kopfzeile sprang beim Öffnen eines Vorgangs auf ein
  anderes Modell zurück.
- Beim Wechsel des Modells galten „Freigeben“, „BPMN-Export“ und „Neue
  Revision“ schon dem neuen, während noch das bisherige zu sehen war.
- Ein Klick ging verloren, wenn sich die Ansicht im selben Moment
  aktualisierte.
- „Speichern“ im Maskendesigner wirkte nach einer Eingabe im Feld „Gruppe“
  nicht beim ersten Klick, und die Vorschau folgte Änderungen verspätet.
- Ein Fehler in einer Ansicht ließ danach jede Ansicht leer.
- „Anlegen“ eines Webhooks sagte nicht, welche Angabe fehlt.
- „Daten eingeben“ erschien auch bei Schritten, die jemand anderes übernommen
  hatte.
- Die Engpass-Tabelle zeigte für übernommene und erledigte Aufgaben immer
  „keine Zeitdaten“.
- Der Hinweis unter der Engpass-Tabelle erklärte „keine Zeitdaten“ bei
  automatischen Schritten und Teilprozessen nicht.
- Eine Meldung kündigte mehrere Gründe an, wo nur einer zu lesen war.
- Einige Meldungen passten nicht zu ihrem Ort, etwa bei Webhook-Adressen ohne
  `https://`.
- Einige Eingabefelder erschienen im dunklen Farbschema weiß und schmaler als
  ihre Nachbarn.
- Hinweise zum Modell und der Probelauf einer Zustellung enthielten
  Umschreibungen statt Umlauten und einen englischen Platzhalter.

**Dokumentation**

- Nach der Anleitung im PITR-Leitfaden blieb das WAL-Archiv leer, weil ein
  Schritt fehlte.
- Die Anleitung zum Wiederherstellen unter Kubernetes setzte die eigenen
  Einstellungen zurück und startete die API mitten im Vorgang.
- Windows-Anleitung und PITR-Leitfaden zeigten ungenaue Antworten und
  Dateinamen; ein anderer HTTPS-Port war nicht beschrieben.
- `SECURITY.md` beschrieb eine veraltete Anmeldung und nannte die unterstützte
  Version ungenau.

## v1.34.3 (27.11.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

**Sicherheit**

- Beide Container-Images vertrauen vier Stammzertifizierungsstellen nicht
  mehr, deren Zwischenzertifikate als kompromittiert gelten. Betroffen waren
  ausgehende verschlüsselte Verbindungen der API (Webhooks,
  Benachrichtigungen, Anmeldung über einen Identitätsanbieter,
  Datenanbindungen) und der Zertifikatsabruf des Webservers im HTTPS-Modus.

## v1.34.2 (27.11.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

**Sicherheit**

- Das Web-Container-Image enthält eine aktualisierte Netzwerkbibliothek des
  Webservers (Schutz vor Überlastung durch präparierte Eingaben).

**Korrektur:** Die Release-Seite von v1.34.2 nennt zusätzlich eine
aktualisierte Liste vertrauenswürdiger Stammzertifikate im API-Container-Image.
Dieser Punkt war in v1.34.2 nicht wirksam: Die betroffenen
Stammzertifikate stammten aus dem Betriebssystem der Images und sind erst
in v1.34.3 entfernt (siehe dort). v1.34.2 und alle älteren Versionen sind
davon betroffen.

## v1.34.1 (15.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

Keine Fehlerbehebungen in dieser Version.

## v1.34.0 (15.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

**Sicherheit**

- Das Zurücksetzen eines Passworts beendet jede Sitzung dieses Logins, auch
  eine, die im selben Moment angemeldet wird.
- Die Anmeldung ist gegen das Ausforschen bestehender Logins abgesichert.
- Bearbeiter sehen nur Vorgänge, an denen sie beteiligt sind; die Meldung
  „nicht gefunden“ lässt nicht mehr erkennen, ob ein Vorgang existiert.
- Ein Bearbeiter-Login ohne Personenzuordnung sieht keine fremden
  Arbeitslisten mehr.
- Der Pflicht-Passwortwechsel nach der Erstanmeldung wird vom Server
  durchgesetzt.
- Der Verbindungstest eines Connectors steht nur Modellierern und
  Administratoren zur Verfügung; Fehlermeldungen von Connectoren nennen keine
  Verbindungsangaben.
- Systemtabellen der angebundenen Datenbank sind für Datenbindungen überall
  gesperrt, auch im BPMN-Import.
- Ein Ad-hoc-Eingriff, eine Vertretung oder eine Eskalation hebt das
  Vier-Augen-Prinzip nicht mehr auf.
- Prüfmuster von Eingabefeldern unterliegen festen Regeln.
- Der Wiederholschutz (`Idempotency-Key`) speichert keine Antwortdaten mehr,
  sondern nur einen Verweis.
- Das Web-Container-Image enthält eine aktualisierte Netzwerkbibliothek des
  Webservers (Schutz vor Überlastung über HTTP/2).

**Betrieb und Datenbank**

- Gleichzeitige Änderungen an Vorgängen, Prozessmodellen und geteilten
  Organisationen gingen teilweise verloren.
- Nach einem Fehler konnten halb angelegte Vorgänge zurückbleiben.
- Gleichzeitige Revisionen über mehrere API-Prozesse konnten dieselbe
  Versionsnummer erhalten, und doppelte Versionsnummern vermehrten sich.
- Zwei Revisionen derselben Version ließen sich beide als neue Version
  freigeben.
- Eine externe Aufgabe konnte an mehrere Worker gehen.
- Webhooks, Pushes und E-Mails konnten mehrfach zugestellt werden; eine
  Zustellung konnte länger als ihr Zeitlimit laufen.
- Das Audit-Protokoll konnte bei gleichzeitigen Ereignissen verzweigen, und
  die Prüfung erkannte veränderte Enden älterer Verzweigungen nicht.
- Der Wiederholschutz (`Idempotency-Key`) wirkte nur innerhalb eines
  API-Prozesses und galt nicht nur für dieselbe Anfrage.
- Zwei gleichzeitig angelegte Logins konnten derselben Person zugeordnet
  werden; ein Login entstand teils ohne Rolle oder für eine unbekannte Person.
- Zwei Administratoren, die sich gleichzeitig löschten, konnten das System
  ohne Administrator lassen.
- Eine hängende oder eingefrorene Datenbank ließ Anfragen unbegrenzt warten;
  nach einem Datenbankausfall arbeitete die API nicht sofort wieder, und
  unerwartete Datenbankfehler antworteten ohne Code.
- Wartungsaktionen hielten den übrigen Betrieb auf.
- Nach dem Zurücksetzen auf die Beispieldaten konnte ein Vorgang ohne
  Prozess zurückbleiben.
- Ein Restore beendete nicht alle Anmeldungen; die Sicherungsliste nannte die
  App-Version nicht.
- Eine geteilte Organisation ließ sich nach einem Update oder mit einem
  älteren Befund nicht mehr pflegen; Modellierer konnten sie nicht pflegen.
- Ein defekter Vorgang hielt die Eskalation aller übrigen an; der Takt der
  Eskalationsprüfung ließ sich unsinnig klein einstellen.
- Ungültige Einstellungen des Verbindungsvorrats wurden nicht erkannt.
- Anmeldung und Bearbeitung warteten ohne Datenbank auf eine
  Verbindungsprüfung.

**Modellierung und Ausführung**

- Ein Schritt ließ sich ohne Pflichtwert oder mit einem Wert außerhalb der
  Eingabeprüfung abschließen; ungültige Datumsangaben und Links wurden
  gespeichert.
- Ein unsinnig großer Zeitwert legte die Arbeitslisten lahm.
- Ein Aufsichtsabschluss konnte einen späteren Vier-Augen-Schritt ohne
  Bearbeiter lassen.
- Die Vier-Augen-Regel galt nicht bei Vertretung; die Vertretung eines
  Ausgeschlossenen folgte nicht genau der Regel.
- Ein gemeldeter fachlicher Fehler ließ den Vorgang still hängen; ein
  fehlgeschlagener Push hängte den Vorgang auf, und ein nie zustellbares
  Push-Ziel blieb unbemerkt.
- Ein von Hand abgeschlossener automatischer Schritt wurde ein zweites Mal an
  ein System ausgegeben; beim Abschluss von Hand wurde der Bearbeiterbezug
  nicht geprüft.
- Eine externe Aufgabe, deren Daten sich nicht lesen ließen, hielt die
  übrigen auf; ein Fehler beim Vorab-Lesen zählte nicht als Fehlversuch.
- Beim Abholen einer externen Aufgabe kamen die Eingaben nicht im Stand des
  Abholens an.
- Die Einstellungen „Backoff (ms)“ und „Timeout (ms)“ wurden übergangen.
- Eine Prüfinstanz konnte echte externe Aktionen auslösen, und was sie
  startete, war keine Prüfinstanz; Bearbeiter sahen und bedienten
  Prüfinstanzen.
- Eine Prüfinstanz eines Entwurfs startete trotz schädlicher Altbefunde.
- Schleifen benachrichtigten nicht in jeder Runde.
- Teilprozesse und Folgeprozesse benachrichtigten, eskalierten und zählten
  Wartezeiten nicht wie direkt gestartete Vorgänge.
- Rückschreiben ohne passenden Datensatz scheiterte unbemerkt; ein
  Lesezugriff über einen eindeutigen Schlüssel nahm bei mehreren Treffern
  still den ersten.
- Eine Datenbindung ließ sich doppelt anlegen.
- Der Verlauf zeigte nicht jede Verzweigungsentscheidung, nicht den Starter
  eines Vorgangs, keine automatisch abgeschlossenen Schritte und eine
  wiederholte Migration doppelt.
- Teilprozesse und Folgeprozesse fehlten in den Kennzahlen.
- Die Submodell-Bibliothek zeigte nicht nur die jüngste freigegebene Version.
- Der Reparaturweg erkannte einen ausgetauschten Altwert nicht als neu.

**Eingaben und Schnittstelle**

- `NaN`, `Infinity`, NUL-Zeichen, ungültig kodierter Text und halbe
  UTF-16-Zeichenpaare in Eingaben führten zu Serverfehlern.
- Zu große Werte eines Workers ergaben einen Serverfehler.
- Eine Begründung aus unsichtbaren, nicht zugewiesenen oder privaten
  Unicode-Zeichen zählte als Begründung.
- Eine Abwesenheit mit nur einer Zonenangabe endete im Serverfehler.
- Webhook-Ziele mit Port 0 wurden angenommen; ein gelöschtes Webhook-Abo
  stellte offene Einträge noch zu.
- Der BPMN-Import antwortete auf beschädigte ProcWorks-Zusatzdaten mit einem
  Serverfehler und nannte bei vertauschten Grenzen, Lücken oder
  Überschneidungen und bei nicht übernommenen Zahlengrenzen keinen treffenden
  Grund.
- Die Absenderadresse der Login-Sperre hing nicht allein von der
  Proxy-Einstellung ab.

**E-Mail-Benachrichtigungen**

- Ein Adressliteral als Absender verhinderte den Start oder ergab Mails ohne
  Umschlag-Absender; der EHLO-Name wurde nicht streng geprüft.
- Der Betreff kam nicht wörtlich an, und Steuerzeichen für die Schreibrichtung
  blieben darin stehen.
- Mails erhielten keine eindeutige `Message-ID`.
- Der Versand wartete auf die Namensauflösung des eigenen Rechners, und die
  Frist für die Bestätigung des Mailservers war zu kurz.
- Bei einer Fehlerantwort gingen Benachrichtigungen nicht sofort hinaus.

**Oberfläche und Bedienung**

- Eine abgelaufene Anmeldung oder ein Sitzungsende im Passwort-Dialog führte
  nicht zur Anmeldemaske; beim Abmelden während des Ladens blieb Inhalt der
  beendeten Sitzung sichtbar, und das Angebot „Kurze Einführung?“ blieb
  stehen.
- Eine während eines Serverausfalls geladene Seite verband sich nicht wieder;
  ein Serverausfall erschien als leere Liste; ein Abbruch beim Speichern
  meldete „bitte wiederholen“ statt eines unklaren Ergebnisses.
- Ein Doppelklick löste eine Aktion zweimal aus; nach „schon erledigt“ war
  die Aufgabenliste nicht sofort aktuell.
- Der Tastaturfokus ging nach dem Anlegen, nach Dialogen, nach „Freigeben“
  und bei der automatischen Aktualisierung verloren; Aufgabenmasken, die mit
  einem Lesefeld beginnen, waren per Tastatur nicht bedienbar.
- Fehlermeldungen, Dialoge, Navigation und gesperrte Knöpfe waren für
  Screenreader und Tastatur nicht erkennbar; der Sprunglink „Zum Inhalt“ war
  nach Benutzung schlecht lesbar.
- Knöpfe in Tabellen verschwanden bei Tablet-Breite; breite Tabellen wurden
  abgeschnitten.
- Im dunklen Farbschema waren Knöpfe schlecht lesbar.
- Die Prozessauswahl war unsortiert, und die Vorauswahl wechselte; nach einem
  Login-Wechsel blieb für Bearbeiter ein Entwurf vorgewählt.
- Prüfinstanzen standen im Monitoring in Liste und Filterzählern; das
  Monitoring nannte die durch Vier-Augen ausgeschlossene Vertretung nicht.
- Hinweise zur Vier-Augen-Regel nannten die falsche Handlung oder rieten zu
  einer Vertretung; der Begründungsdialog nannte beim automatischen Schritt
  den falschen Anlass; „Problem melden“ verlangte keine sichtbare Begründung.
- Die Rückfrage beim Löschen eines Datenelements nannte die betroffenen
  Schritte nicht.
- Der Passwortdialog nach dem Laden des Order-to-Cash-Beispiels nannte
  falsche Logins; „Meine Aufgaben“ erschien nach der Anmeldung langsam, und
  die Anmeldung bei vielen Prozessen dauerte lange.
- Die Pille „angeboten“ war schlecht lesbar.

**Dokumentation**

- Hilfe und Anleitungen nannten Befunde, die es nicht gibt; der
  Betriebs-Backup-Leitfaden und die Windows-Anleitung beschrieben
  Wiederherstellen, Selbsttest, Sitzungen und Versionsangabe ungenau; der
  Integrations-Leitfaden nannte den Geltungsbereich des `Idempotency-Key`
  nicht.

## v1.33.2 (09.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Mit PostgreSQL ließ sich kein Vorgang mehr starten und kein Prozessmodell,
  keine Vorlage und kein Organisationsmodell mehr anlegen: Die Anfrage blieb
  ohne Ende hängen. Mit Beispieldaten startete der Server gar nicht.

## v1.33.1 (09.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Zahlenangaben im Prozessmodell (Wertgrenzen von Entscheidungen und
  Wiederholungen, Grenzen von Eingabefeldern, Höchstdauer, Soll-Zeit,
  Prozesstermin, Zeitpunkt einer Eskalationsstufe) nahmen über die
  Schnittstelle auch „keine Zahl“ oder „unendlich“ an und wurden dann still
  übergangen.
- Vorgangsdaten vom Typ Kommazahl nahmen über die Schnittstelle „keine Zahl“
  oder „unendlich“ an; ein solcher Wert umging die Grenzen des Eingabefelds,
  und eine Entscheidung nach Wertbereichen nahm still den letzten Weg.
- Beim Umstellen eines einzelnen Vorgangs über die Schnittstelle ließen sich
  bereits erfasste Werte ohne Begründung überschreiben, und Werte wurden
  ungeprüft übernommen.
- Nach einem Update konnte der Browser eine zwischengespeicherte ältere
  Fassung des Web-Clients verwenden.
- Der Filter „Nur kritische“ der Arbeitsliste war falsch beschriftet.

## v1.33.0 (08.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version. Sie ändert die Bereitstellung: Das
Repository enthält nur noch die aktuelle Version, das Update läuft über
`git fetch` und `git reset --hard` (README, Abschnitt „Versionen und
Updates“), und diese Versionshistorie nennt für jede Version die behobenen
Fehler.

## v1.32.2 (07.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Das Web-Image wird wieder gebaut. Bei v1.32.1 scheiterte sein Bau; dort gab
  es nur das API-Image.
- Alle Fehlerbehebungen aus v1.32.1 sind enthalten.

## v1.32.1 (07.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.** Diese Version wurde nie vollständig ausgeliefert: Ihr
Web-Image fehlte.

### Behoben

- Mehrere API-Prozesse gegen dieselbe Datenbank (etwa unter Kubernetes)
  vergeben nie mehr dieselbe Kennung für einen neuen Vorgang, Prozess, eine
  Vorlage oder ein Organisationsmodell. Bisher konnte ein neuer Eintrag ohne
  Hinweis einen bestehenden ersetzen. Docker Compose startet nur einen
  API-Prozess und war nicht betroffen.

## v1.32.0 (02.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Nach dem Abmelden oder einem Wechsel der Anmeldung im selben Browser blieb
  der zuletzt geöffnete Vorgang der vorigen Person sichtbar. Jetzt werden alle
  Daten der vorigen Sitzung verworfen.
- Aufgaben aus Test-Instanzen erschienen in echten Arbeitslisten und ließen
  sich dort übernehmen und abschließen.
- Die automatische Aktualisierung verwarf ungespeicherte Eingaben; ein Klick
  neben einen Dialog verwarf ebenfalls schon gemachte Eingaben.
- Das Initialpasswort eines neu angelegten Logins wurde nicht angezeigt.
- Leser bekamen Aktionen angeboten, die sie nicht ausführen dürfen.
- Unumkehrbare Aktionen ließen sich versehentlich per Enter auslösen.
- Der E-Mail-Ausgang meldete ohne Mailserver „zugestellt“ statt „verworfen“.
- „Niemand zuständig“ übersah Schritte, deren Zuständige keinen Login haben.
- Monitoring-Kacheln, Durchlaufzeit und Engpässe zählten unterschiedliche
  Vorgänge.
- Ein leerer Entscheidungszweig war unsichtbar und ließ sich nicht wieder
  füllen; das „+“ am Anfang eines Zweigs meldete einen Fehler.
- Die klassische Modellier-Ansicht bot nicht alle Funktionen der
  Karten-Ansicht.
- „+ Datenbindung“ in der Datensicht band immer als Pflicht.
- Eigene Vorlagen ließen sich nicht mehr löschen.
- Ein Entscheidungsmerkmal, das nicht gelöscht oder umgetypt werden kann,
  wurde mit einer irreführenden Meldung abgelehnt; Modellhinweise nannten
  interne Kennungen statt Schrittnamen.
- Im Order-to-Cash-Beispiel entschied ein unklar beschrifteter Haken über
  Verbuchung oder Mahnung; die Maske fragt jetzt „Zahlung eingegangen?“.
- Der Masken-Designer verlor den ersten Klick auf „+ Feld hinzufügen“;
  mehrspaltige Eingabemasken wurden gequetscht dargestellt; Ankreuzfelder
  trugen einen Pflicht-Stern ohne Wirkung.
- Darstellung: überlappende Beschriftungen im Kontrollfluss, zu schmale
  Dialoge, Meldungen über den Knöpfen offener Dialoge, Kopfzeile bei
  Laptop-Breite, Tour-Popups über ihrem Ziel, schwarze Kästen in der
  Prozesslandkarte, Smartphone-Ansicht der Listen und der Anmeldung, zu
  geringer Kontrast im hellen Farbschema.
- Englische Rohtexte und nicht-deutsche Zahlen- und Datumsformate in der
  Oberfläche.
- Der Webhook-Probelauf zeigte nach einer Änderung das alte Ergebnis.
- Hilfe, Touren und Mitarbeiter-Anleitung stimmten nicht mit der Oberfläche
  überein.

## v1.31.0 (01.10.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Das Helm-Chart ließ sich ohne eigene Werte nicht installieren, weil es einen
  Platzhalter statt der veröffentlichten Images verwendete.

## v1.30.0 (28.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Bearbeiter sahen und lösten Inzidente auch von Vorgängen, an denen sie nicht
  beteiligt sind.
- Eine falsche API-Adresse in der Seitenleiste führte zu unverständlichen
  Meldungen bei jedem Aufruf.
- Dialoge ließen sich nicht vollständig per Tastatur bedienen; die Seite
  dahinter blieb bedienbar.

## v1.29.0 (28.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Aktionen auf Vorgänge, an denen ein Bearbeiter nicht beteiligt
  ist, verraten nichts mehr über diese Vorgänge; der Server antwortet wie beim
  Lesen mit „nicht gefunden“.
- Ein Schritt mit Soll-Zeit, Priorität oder E-Mail-Benachrichtigung ließ sich
  nicht ad hoc aus einem laufenden Vorgang entfernen.

## v1.28.0 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Laufende Vorgänge ändern nur noch Modellierer und
  Administratoren, bei echten Vorgängen mit Pflicht-Anlass; der Verlauf nennt
  Person, Anlass und Schritt.
- Sicherheit: Bearbeiter stellen nur noch Vorgänge, an denen sie beteiligt
  sind, auf eine neue Prozessversion um.
- Sicherheit: Beispieldaten legen keine Anmeldungen mit bekanntem Passwort
  mehr an.
- Vier-Augen-Prinzip: Eine Abteilungsleitung konnte ihre eigene Arbeit
  genehmigen. Jetzt ist die übergeordnete Abteilung zuständig, und keine
  Vertretung gibt eine Genehmigung an die Person zurück, deren Arbeit
  genehmigt wird.

## v1.27.2 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Nach einem Neustart des Servers konnten neue Vorgänge und Prozesse
  gespeicherte mit gleicher Kennung ersetzen. Die Zählung setzt jetzt hinter
  dem gespeicherten Bestand fort.

## v1.27.1 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Beim Abschließen eines Schritts lassen sich nur noch Werte
  setzen, die dieser Schritt schreibt.

## v1.27.0 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Der Abschluss eines Schritts prüfte übergebene Werte nicht gegen ihren
  Datentyp; ein ungültiger Ja/Nein-Wert konnte still eine Verzweigung
  steuern.

## v1.26.0 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein nicht-numerischer Schwellwert verschwand still statt als Fehler gemeldet
  zu werden.
- Lange Bezeichnungen sprengten Dialoge; Links waren im dunklen Farbschema
  schlecht lesbar.
- Die Einführung für Administratoren ließ sich am Smartphone nicht
  durchlaufen.
- Uneinheitliche Begriffe und Umschreibungen statt Umlauten in der
  Oberfläche.

## v1.25.0 (27.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein Neustart des Servers meldete alle Personen ab. Mit PostgreSQL
  überstehen Anmeldungen jetzt Neustart und Update; Passwort-Reset und
  Löschen beenden die Anmeldung sofort.
- Fehlermeldungen blieben auch nach einer erfolgreichen Folgeaktion stehen.
- Das Monitoring zeigte eine ausgewählte Instanz nicht sofort im aktuellen
  Zustand.

## v1.24.0 (26.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Vorgangsdaten lassen sich nicht mehr unbemerkt ändern.
  Bearbeiter setzen nur Werte ihres eigenen offenen Schritts, Korrekturen
  durch Modellierer und Administratoren brauchen eine Begründung, jede
  Änderung steht im Verlauf.
- Sicherheit: Bearbeiter sehen nur noch Vorgänge, an denen sie beteiligt sind
  oder waren.
- Sicherheit: Anmeldeversuche werden nach wiederholten Fehlversuchen
  gedrosselt.
- Sicherheit: Die Oberfläche lässt sich nicht mehr in fremde Seiten einbetten
  und lädt nur eigene Skripte.
- Sicherheit: Das Testlesen eines Connectors ist auf angebotene Tabellen und
  auf Modellierer und Administratoren beschränkt.
- Etwa 180 Prüfmeldungen erschienen als englischer Rohtext.
- Vorgänge, für die niemand zuständig ist, fielen nur in der Detailansicht
  auf; das Monitoring zeigt sie jetzt.
- Eine Bearbeiterregel mit „außer“, die niemanden übrig lässt, ließ sich
  freigeben.
- Ein ad hoc eingefügter Schritt hatte keinen Bearbeiter und stand in keiner
  Arbeitsliste.
- Ja/Nein-, Zahl- und Datumsfelder wurden ohne Eingabemaske still umgedeutet.

## v1.23.2 (24.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Eine Schleife, die eine Verzweigung überkreuzt, wurde beim BPMN-Import nicht
  abgewiesen; Vorgänge solcher Modelle konnten hängen bleiben.
- Ein Login ohne Bearbeiterzuordnung konnte im Namen einer anderen Person
  arbeiten. Persönliche Logins handeln jetzt nur noch als sie selbst.

## v1.23.1 (23.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein BPMN-Import konnte ein vorhandenes, auch freigegebenes Modell
  überschreiben. Ein Import legt jetzt immer einen neuen Prozess an.

## v1.23.0 (23.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Zwei Schritte der geführten Tour ließen sich bei Laptop-Höhe nicht
  ausführen.
- Die Soll/Ist-Karte war beim ersten Öffnen leer.
- Teilprozesse galten im Soll/Ist als „nie ausgeführt“; endete ein Vorgang
  mit einem Teilprozess, fehlte sein Abschluss im Verlauf und in den
  Kennzahlen.
- Der Verlauf nannte bei einer Migration „System“ statt der auslösenden
  Person.
- Die Mehrfachzuordnung fehlte im Dialog der Ressourcensicht.
- Die Beispieldaten hatten keinen Zeitverlauf, die Zeitauswertung zeigte
  deshalb nichts.
- Webhook-Meldungen erschienen auf Englisch und ohne Vorschlag.

## v1.22.0 (23.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Das Testlesen einer Datenanbindung zeigte keine Datensätze.
- „Meine Aufgaben“ hing vom oben gewählten Prozess ab und zeigte teils
  interne Kennungen statt Namen.
- Ein BPMN-Export und -Reimport verlor Bearbeiterregeln, Eingabemasken,
  Termine, Prioritäten, Eskalationen und E-Mail-Bindungen.

## v1.21.0 (22.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.20.0 (21.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Der Masken-Designer verlor beim Speichern die Hilfetexte der Felder.

## v1.19.0 (21.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Ausgehende Webhooks erreichen nur zulässige Ziele. Das Ziel wird
  bei jeder Zustellung erneut geprüft, Weiterleitungen werden nicht befolgt,
  und eine Egress-Sperre stoppt auch bereits eingereihte Zustellungen.

## v1.18.0 (21.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Eine Migration konnte einem späteren Schritt eine Pflichteingabe entziehen.
  Sie verlangt dafür jetzt einen Startwert.

## v1.17.1 (21.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Fehlermeldungen verschwanden nach sieben Sekunden, oft bevor sie gelesen
  waren.
- Die Schritt-Karte verlangte fälschlich einen Dienst für die Freigabe.
- Zwei Schritte der Modellierer-Tour ließen sich in der Karten-Ansicht nicht
  ausführen.
- Die Hinweisleiste der Online-Demo verdeckte Bedienelemente.

## v1.17.0 (21.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein Login ohne Bearbeiterzuordnung konnte einen Schritt mit
  Bearbeiterregel ohne Prüfung abschließen, auch am Vier-Augen-Prinzip vorbei.
  Ein solcher Abschluss verlangt jetzt eine Begründung und steht als
  Aufsichtseingriff im Verlauf.
- Der Verlauf nannte bei solchen Abschlüssen „System“ statt der Person.

## v1.16.3 (09.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Bibliotheken des Webservers im Web-Image auf Stände ohne
  bekannte Lücken angehoben.

## v1.16.2 (09.09.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Überkreuzte Verzweigungen wurden nicht erkannt; solche Modelle ließen sich
  freigeben, ihre Vorgänge aber nie abschließen. Betroffen war vor allem der
  BPMN-Import.
- Bedingte Folgeprozesse konnten den Abschluss eines Vorgangs dauerhaft
  blockieren.
- Teilprozess-Eingaben wurden nicht darauf geprüft, ob sie beim Aufruf
  gefüllt sind.
- Externe Datenelemente ließen sich nicht als Pflichtangabe lesen; bei
  Datensatz-Bindungen fehlte die Prüfung des Schlüsselfelds.
- Die geführte Tour zeigte bei einer Ablehnung nur „Fehler“ statt der
  Begründung.

## v1.16.1 (30.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.16.0 (30.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Das Web-Image übersetzt seinen Webserver mit aktueller
  Go-Version; bekannte Lücken der vorher übernommenen Fassung entfallen.
- Sicherheit: Das API-Image spielt die Sicherheitsupdates seines Basis-Image
  ein.
- Dokumentation: zerstörte Sonderzeichen in README und Anleitungen
  wiederhergestellt; die Kern-README beschreibt den tatsächlichen
  Funktionsumfang.

## v1.15.0 (09.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.14.0 (09.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein Schritt mit Zeitvorgabe oder Benachrichtigung ließ sich nicht
  entfernen.

## v1.13.0 (03.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Der Beispiel-Beschaffungsantrag ließ sich starten, aber von niemandem zu
  Ende spielen, weil für den Einkauf keine Anmeldung existierte.

## v1.12.0 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.11.0 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.10.0 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Sicherheit: Das API-Image enthält kein Build-Werkzeug mehr; der
  Sicherheits-Scan meldet keinen Fund.

## v1.9.2 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Erste Version der Reihe 1.9 mit beiden Container-Images; für v1.9.0 und
  v1.9.1 fehlten sie ganz oder teilweise.
- Sicherheit: eine Bibliothek im API-Image auf einen Stand ohne bekannte Lücke
  angehoben.

## v1.9.1 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.** Diese Version wurde nie vollständig ausgeliefert: Ihr
API-Image fehlte.

### Behoben

- Sicherheit: eine Bibliothek im API-Image auf einen Stand ohne bekannte Lücke
  angehoben.

## v1.9.0 (02.08.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.** Diese Version wurde nie vollständig ausgeliefert: Ihre
Container-Images fehlten.

### Behoben

- „Frist ändern“ öffnete den Dialog ohne die gesetzten Werte.
- Die Datenherkunft-Pfeile lagen nach dem Anklicken eines Schritts meist
  außerhalb des sichtbaren Bereichs.

## v1.8.1 (21.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Auf niedrigen Fenstern war das untere Ende von Menü und rechter Spalte
  nicht erreichbar.

## v1.8.0 (21.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Der Seitenhintergrund verrutschte beim Scrollen.
- „Weiter“ und „Zurück“ im Tutorial flackerten und ließen sich kaum klicken.
- Nach einem Benutzerwechsel im selben Browser wurde das Tutorial nicht mehr
  angeboten.
- Zwei Schritte der Modellierer-Tour ließen sich nicht ausführen; die Seite
  ließ sich während eines Mitmach-Schritts nicht rollen.

## v1.7.1 (19.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- In der Online-Demo verdeckte die Hinweisleiste das Tutorial-Fenster.
- Ein Tutorial-Fenster mit langem Text ließ sich nicht weiterklicken.

## v1.7.0 (19.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Ein Schritt der Modellierer-Tour ließ sich nicht ausführen.
- In „Meine Aufgaben“ konnten Bereiche doppelt erscheinen.
- Während der geführten Tour ließ sich kein Datum auswählen.
- Online-Demo: Beim Start erschien gelegentlich eine weiße Seite.

## v1.6.0 (18.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- iOS: Safari zoomte beim Antippen eines Eingabefelds hinein und nicht wieder
  heraus; Seitenende und Menü lagen hinter der Browserleiste.

## v1.5.0 (16.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.4.0 (16.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Online-Demo: Neue Demo-Instanzen starteten nicht (Fehler 502). Die
  ausgelieferte Software war nicht betroffen.

## v1.3.0 (13.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Beim Verschieben des Kontrollflusses wurden Seiteninhalte markiert.
- Beschriftungen der Datenherkunft-Linien wurden am oberen Rand
  abgeschnitten.

## v1.2.0 (08.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.1.0 (04.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.0.1 (04.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

Keine Fehlerbehebungen in dieser Version.

## v1.0.0 (04.07.2026) – veraltet

**Veraltet – nicht mehr verfügbar; bitte auf die aktuelle Version
aktualisieren.**

### Behoben

- Der Web-Client startete nicht und zeigte dauerhaft „getrennt“.
- Der Beispielprozess „Beschaffungsantrag“ ließ sich in der Oberfläche nicht
  abschließen.
