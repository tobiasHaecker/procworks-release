// SPDX-License-Identifier: BUSL-1.1
"use strict";

/* ProcWorks Web-Client - Meldungskatalog.
 *
 * Der eine Katalog, der Regelbefunde, Engine-Ablehnungen und Importfehler
 * des Kerns aus ``code``/``params`` in deutschen Text uebersetzt
 * (``findingText``).
 *
 * Klassisches Skript ohne Build: index.html laedt es in fester Reihenfolge
 * vor app.js, alle Skripte teilen sich den globalen Gueltigkeitsbereich.
 * Beim Laden ausgefuehrter Code darf nur Deklarationen aus diesem oder
 * einem frueher geladenen Skript verwenden.
 */

// --------------------------------------------------------------------------
// Meldungskatalog fuer Regelbefunde
// --------------------------------------------------------------------------

/**
 * Deutsche Texte je Befund-Code (``ValidationFinding.code``).
 *
 * Der Kern bleibt sprachneutral: Er liefert neben der technischen, englischen
 * ``message`` einen Code und die menschenlesbaren Teile (Schritt- und
 * Elementnamen, nie IDs) als ``params``. Formuliert wird ausschliesslich hier --
 * EIN Katalog fuer alle Anzeigestellen (Fehlermeldung, Befundliste, Karte,
 * Statusleiste, Marker am Knoten, Migrationsassistent), damit sie nicht
 * auseinanderlaufen. Frueher erschienen Ablehnungen englisch und mit interner
 * Knoten-ID („act_246“).
 *
 * Jeder Eintrag liefert ``{ text, hint }``: ``text`` sagt, was nicht geht,
 * ``hint`` (optional) was zu tun ist. Fehlt ein Code, faellt ``findingText``
 * auf die Kernmeldung zurueck; ``FINDING_FALLBACK_RULES`` im Waechter
 * dokumentiert, welche Regeln bewusst noch nicht uebersetzt sind.
 */
/** Namen der Objektarten fuer „gibt es nicht / gibt es schon“ (Code OP.*). */
const OP_KIND_NAMES = {
  __proto__: null,
  node: "Der Schritt", data_element: "Das Datenelement", role: "Die Rolle", org_unit: "Die Abteilung",
  agent: "Die Person", follow_up: "Der Folgeprozess", activity_template: "Die Dienst-Vorlage", connector: "Der Connector",
  schema: "Der Prozess", template: "Die Vorlage", org_model: "Die Organisation",
  instance: "Der Vorgang", external_task: "Die externe Aufgabe", incident: "Der Inzident",
  data_access: "Die Datenbindung", template_parameter: "Der Parameter eines Dienstes",
};

/** Wozu eine Kennung aus einer BPMN-Datei gehoert (Parameter ``kind`` von BPMN.bad-id). */
const BPMN_ID_KINDS = {
  __proto__: null,
  process: "ID des Prozesses", schema: "Kennung des neuen Modells", node: "ID eines Schritts, Gateways oder Ereignisses",
  data_element: "Datenelement", connector: "Connector", activity_template: "Dienst-Vorlage",
  role: "Rolle", org_unit: "Abteilung", agent: "Person", form_field: "Feld einer Aufgabenmaske",
  template_parameter: "Name eines Dienst-Parameters",
};

/**
 * Warum eine Kennung nicht geht und was erlaubt ist (Codes ``OP.bad-id``,
 * ``BPMN.bad-id``).
 * @param {{problem?: string, max?: string}} p Parameter des Befunds; ``problem``
 *   ist ``length``, ``reserved``, ``empty``, ``characters`` oder, nur beim
 *   Import, ``mismatch`` (das Objekt steht unter einer anderen Kennung in der
 *   Datei) oder ``duplicate`` (zwei Objekte tragen dieselbe).
 *   Ein Dienst-Parameter (``kind`` ``template_parameter``) darf alle Zeichen haben.
 * @returns {string} ein bis zwei Saetze
 */
function idProblemText(p) {
  const allowed = "Erlaubt sind Buchstaben, Ziffern, „_“, „-“ und „.“ (keine Leerzeichen, nicht nur Punkte).";
  if (p.problem === "length") return `Sie ist zu lang – möglich sind höchstens ${p.max} Zeichen.`;
  if (p.problem === "reserved") return "Dieses Wort ist im Browser fest vergeben und kann keine Kennung sein.";
  if (p.problem === "duplicate") return "In der Datei gibt es sie mehrfach – welches Element gemeint ist, bleibt offen.";
  if (p.problem === "mismatch") return "In der Datei steht das Objekt unter einer anderen Kennung.";
  if (p.problem === "empty") return p.kind === "template_parameter" ? "Sie ist leer." : `Sie ist leer. ${allowed}`;
  return allowed;
}

/** Zustaende einer externen Aufgabe (Parameter ``state`` von ET.not-locked). */
const EXTERNAL_TASK_STATE_NAMES = {
  __proto__: null,
  CREATED: "wartet auf Abholung", LOCKED: "gesperrt", COMPLETED: "erledigt",
  INCIDENT: "Inzident", BPMN_ERROR: "mit Fachfehler beendet",
  CANCELLED: "verworfen, nicht mehr benötigt",
};

/** Texte fuer „geht an dieser Knotenart nicht“ (Code OP.wrong-node-kind, Parameter ``what``). */
const OP_WRONG_KIND = {
  __proto__: null,
  loop_decision: "Eine Wiederholungsbedingung gehört an ein Schleifenende.",
  sync: "Warte-Beziehungen verbinden nur Aufgaben-Schritte.",
  rename: "Nur Schritte und Teilprozesse lassen sich umbenennen.",
  move: "Nur Schritte und Teilprozesse lassen sich verschieben.",
  empty_branch: "Einen leeren Zweig gibt es nur an einer Entscheidung.",
  data_access: "Daten lassen sich nur an Aufgaben-Schritte binden.",
  input_mask: "Eine Eingabemaske gibt es nur an Aufgaben-Schritten.",
  service: "Ein Dienst lässt sich nur an Aufgaben-Schritte binden.",
  staff_rule: "Bearbeiter lassen sich nur Aufgaben-Schritten zuordnen.",
  subprocess_convert: "Nur ein Aufgaben-Schritt lässt sich in einen Teilprozess umwandeln.",
  subprocess: "Das ist kein Teilprozess-Schritt.",
  value_class: "Eine Wertklasse tragen nur Schritte und Teilprozesse.",
  automation: "Eine Automatik lässt sich nur an Aufgaben-Schritten einstellen.",
  priority: "Eine Priorität tragen nur Schritte und Teilprozesse.",
  mail: "Eine E-Mail-Benachrichtigung gibt es nur an Aufgaben-Schritten.",
  time_constraint: "Zeitvorgaben tragen nur Schritte und Teilprozesse.",
};

/**
 * Was zu tun ist, wenn offen blieb, ob ein Passwortwechsel gespeichert ist
 * (``AUTH.change-no-answer``, ``AUTH.change-outcome-open``).
 */
const CHANGE_MAY_BE_STORED_HINT = "Bitte erneut versuchen. Wird das aktuelle Passwort dann nicht mehr angenommen, gilt schon das neue: die Seite neu laden und sich, falls gefragt, damit anmelden.";

const FINDING_TEXTS = {
  __proto__: null,
  "D1.read-before-write": (p) => ({
    text: `„${p.step}“ würde „${p.element}“ lesen, bevor es auf jedem Weg geschrieben wurde.`,
    hint: `Den Schritt hinter einen Schritt legen, der „${p.element}“ schreibt – oder die Bindung nicht als Pflicht setzen.`,
  }),
  "D1.write-missing": (p) => ({
    text: `„${p.step}“ lässt sich erst abschließen, wenn „${p.element}“ einen Wert hat – das Feld ist Pflicht.`,
    hint: "Ein späterer Schritt verlässt sich auf diesen Wert.",
  }),
  "K2.start-count": (p) => ({ text: `Ein Prozess braucht genau einen Start, hier sind es ${p.count}.` }),
  "K2.end-count": (p) => ({ text: `Ein Prozess braucht genau ein Ende, hier sind es ${p.count}.` }),
  "K1.dangling-edge": (p) => ({
    text: `Das Modell ist beschädigt: Eine Verbindung von „${p.from}“ nach „${p.to}“ verweist auf einen Schritt, den es nicht gibt („${p.missing}“).`,
    hint: "In der Oberfläche lässt sich das nicht reparieren. Das Modell neu anlegen oder importieren und dieses nicht weiter verwenden – oder den Administrator bitten, eine Datensicherung von vor der Beschädigung einzuspielen (das setzt alle Daten auf deren Stand zurück).",
  }),
  "K1.unbalanced": (p) => ({
    text: `Die Verzweigungen sind nicht vollständig: ${p.splits}× ${p.kind}, aber ${countLabel(Number(p.joins), "passende Zusammenführung", "passende Zusammenführungen")}.`,
    hint: "Jede Verzweigung braucht genau eine Zusammenführung derselben Art. Beim BPMN-Import zählt auch ein Schritt mit mehreren ausgehenden bzw. eingehenden Pfeilen als Verzweigung bzw. Zusammenführung.",
  }),
  "K1.wrong-join": (p) => ({
    text: `„${p.split}“ wird von „${p.join}“ geschlossen – das ist die falsche Art der Zusammenführung.`,
    hint: "Eine parallele Verzweigung schließt eine parallele Zusammenführung, eine Entscheidung eine Entscheidungs-Zusammenführung.",
  }),
  "K1.shared-join": (p) => ({
    text: `„${p.join}“ schließt zwei Verzweigungen zugleich – die Blöcke überkreuzen sich.`,
    hint: "Jeder Block muss vollständig innerhalb oder außerhalb eines anderen liegen.",
  }),
  "K1.unpaired": (p) => ({
    text: `Zu „${p.step}“ gibt es keine eindeutig passende Zusammenführung.`,
    hint: "Das Modell ist nicht sauber blockstrukturiert (typisch bei importiertem BPMN).",
  }),
  "K6.crosses-branch": (p) => ({
    text: `Die Schleife ab „${p.loop}“ überkreuzt die Verzweigung „${p.split}“: Anfang und Ende liegen nicht im selben Zweig.`,
    hint: "Eine Schleife muss ganz innerhalb eines Zweigs liegen oder die ganze Verzweigung umschließen (typisch bei importiertem BPMN).",
  }),
  // Steht vor den Befunden einer Ablehnung, die nicht alle auffuehrt.
  "VALIDATION.more-findings": (p) => ({
    text: p.limit === "1"
      ? "Es gibt mehr als einen Fehler; hier steht der erste."
      : `Es gibt mehr als ${p.limit} Fehler; hier stehen die ersten ${p.limit}.`,
    hint: "Diese beheben und es erneut versuchen – oft haben viele Meldungen dieselbe Ursache.",
  }),
  "K3.unreachable": (p) => ({
    text: `„${p.step}“ ist vom Start aus nicht erreichbar.`,
    hint: "Typisch bei importiertem BPMN: der Schritt hängt an keiner Verbindung vom Start.",
  }),
  "K3.dead-end": (p) => ({
    text: `Von „${p.step}“ aus geht es nicht zum Ende weiter (Sackgasse).`,
    hint: "Jeder Schritt braucht einen Weg zum Ende.",
  }),
  "D2.parallel-writes": (p) => ({
    text: `„${p.a}“ und „${p.b}“ laufen parallel und schreiben beide „${p.element}“ – welcher Wert gilt, wäre Zufall.`,
    hint: "Nur einen der beiden Schritte schreiben lassen oder die Schritte nacheinander anordnen.",
  }),
  "Z2.nobody": (p) => ({
    text: `Für „${p.step}“ gibt es niemanden, der die Bearbeiterregel erfüllt.`,
    hint: "Der Rolle oder Abteilung mindestens eine Person zuordnen.",
  }),
  "Z3.reference-not-before": (p) => ({
    text: `„${p.step}“ bezieht sich auf die Person aus „${p.ref}“ – dieser Schritt läuft aber nicht auf jedem Weg vorher.`,
    hint: "Einen Schritt wählen, der garantiert vorher erledigt ist.",
  }),
  "Z4.automatic-with-staff": (p) => ({
    text: `„${p.step}“ läuft automatisch und darf deshalb keine Bearbeiterzuordnung haben.`,
  }),
  "T2.deadline": (p) => ({
    text: `Der längste Weg dauert ${fmtDuration(Number(p.critical))} und passt nicht in den Termin von ${fmtDuration(Number(p.deadline))}.`,
    hint: "Soll-Zeiten der Schritte verkürzen oder den Termin verlängern.",
  }),
  "B2.no-staff": (p) => ({
    text: `„${p.step}“ hat keine Bearbeiterzuordnung und würde in keiner Arbeitsliste erscheinen.`,
    hint: "Dem Schritt eine Rolle, Abteilung oder Person zuordnen.",
  }),
  "R0.not-draft": () => ({
    text: "Dieses Schema ist freigegeben und damit unveränderlich.",
    hint: "Für Änderungen eine neue Revision anlegen.",
  }),
  "LC.not-draft": () => ({ text: "Nur ein Entwurf kann freigegeben werden." }),
  "LC.not-released": () => ({ text: "Eine neue Revision lässt sich nur von einer freigegebenen Version anlegen." }),
  "LC.not-latest": (p) => ({
    text: `Von dieser Version gibt es schon eine neuere freigegebene Version (Version ${p.version}).`,
    hint: "Eine Revision bitte von der neuesten freigegebenen Version anlegen – sonst entstünde eine zweite Version mit derselben Nummer.",
  }),
  "LC.open-revision": (p) => ({
    text: `Zu diesem Prozess gibt es schon eine offene Revision (Version ${p.version}, noch im Entwurf).`,
    hint: "Bitte diesen Entwurf weiterbearbeiten und freigeben; danach lässt sich die nächste Revision anlegen.",
  }),
  // Nur Entwuerfe aus der Zeit, als zwei Revisionen derselben Version noch
  // moeglich waren: Die Nummer ist schon vergeben, der Entwurf bleibt Entwurf.
  "LC.version-taken": (p) => ({
    text: `Version ${p.version} dieses Prozesses ist bereits freigegeben – ein zweiter Entwurf mit derselben Nummer lässt sich nicht freigeben.`,
    hint: "Die Änderungen in eine Revision der neuesten freigegebenen Version übernehmen; dieser Entwurf kann danach entfallen.",
  }),
  "D3.unknown-element": (p) => ({ text: `Das Datenelement „${p.element}“ gibt es in diesem Schema nicht.` }),
  "D6.not-writable": (p) => ({
    text: `„${p.step}“ setzt „${p.element}“ nicht – dieser Wert lässt sich beim Abschluss nicht ändern.`,
    hint: "Werte gibt nur der Schritt ein, der sie schreibt. Eine Korrektur nimmt die Prozessverantwortung vor.",
  }),
  "D6.unknown-element": (p) => ({ text: `„${p.element}“ ist kein Datenelement dieses Prozesses.` }),
  "D3.wrong-type": (p) => ({
    text: `Der Wert für „${p.element}“ passt nicht zum Typ ${typeName(p.type)}.`,
    hint: {
      DECIMAL: "Ein Betrag hat höchstens zwei Nachkommastellen.",
      DATE: "Ein Datum ist ein echter Kalendertag in der Form JJJJ-MM-TT, z. B. 2026-03-31.",
      URI: "Ein Link beginnt mit http://, https:// oder mailto:.",
    }[p.type],
  }),
  "M0.not-candidate": () => ({ text: "Diese Instanz läuft nicht auf einer früheren Version dieses Schemas." }),
  "M0.already-on-target": () => ({
    text: "Diese Instanz läuft bereits auf dieser Version – es gibt nichts zu migrieren.",
  }),
  // Wer einen Vorgang auf welche Version umstellen darf, entscheidet der Kern:
  // Bearbeiter nur auf die angebotene neuere Version (``offered``, leer wenn
  // es keine gibt); jedes andere Ziel ist ein Aufsichtseingriff.
  "M0.not-offered": (p) => ({
    text: `Auf Version v${p.version} kannst du diesen Vorgang nicht umstellen.`,
    hint: (p.offered ? `Dir wird der Wechsel auf die neueste Version v${p.offered} angeboten. ` : "")
      + "Den Wechsel auf eine andere Version – etwa zurück auf eine ältere – kann nur die Prozessverantwortung (Modellierer oder Administrator) vornehmen, mit einem Anlass, der im Verlauf festgehalten wird.",
  }),
  "M1.not-released": (p) => ({
    text: `Die Zielversion v${p.version} ist noch nicht freigegeben.`,
    hint: "Erst freigeben, dann migrieren.",
  }),
  "M1.incorrect": (p) => ({ text: `Die Zielversion ist nicht korrekt (Regel ${p.rule}).` }),
  // Pruefinstanz eines Entwurfs mit einem alten Befund, gegen den die Laufzeit
  // nicht geschuetzt ist (gleiche Duldung wie bei der Migration).
  "LC.test-incorrect": (p) => ({
    text: `Eine Prüfinstanz lässt sich erst starten, wenn der Befund zu Regel ${p.rule} behoben ist.`,
    hint: "Den Befund in der Befundliste des Entwurfs korrigieren und dann die Prüfinstanz starten.",
  }),
  "M2.step-removed": (p) => ({
    text: `Der bereits bearbeitete Schritt „${p.step}“ fehlt in der neuen Version.`,
    hint: "Bereits erledigte Schritte dürfen in der neuen Version nicht entfernt werden. Diese Instanz läuft sicher auf ihrer Version weiter.",
  }),
  "M2.step-changed": (p) => ({ text: `Der bereits bearbeitete Schritt „${p.step}“ ist in der neuen Version kein Schritt derselben Art mehr.` }),
  "M2.path-changed": (p) => ({
    text: `Die neue Version ändert den bereits durchlaufenen Weg zwischen „${p.from}“ und „${p.to}“.`,
    hint: "Eine laufende Instanz kann nur in den Teil wechseln, der noch vor ihr liegt – der bereits durchlaufene Weg muss gleich bleiben.",
  }),
  "M3.rewired": (p) => ({
    text: `Nach dem erledigten Schritt „${p.step}“ ginge es in der neuen Version anders weiter.`,
    hint: "Die Instanz steht schon dahinter – sie läuft sicher auf ihrer Version weiter.",
  }),
  "M3.running-removed": (p) => ({ text: `Der gerade laufende Schritt „${p.step}“ ist in der neuen Version kein ausführbarer Schritt mehr.` }),
  "M4.missing-data": (p) => ({
    text: `„${p.step}“ braucht „${p.element}“, aber die Instanz hat dafür keinen Wert, und kein späterer Schritt liefert ihn.`,
    hint: `Bei der Migration einen Startwert für „${p.element}“ angeben. Das kann die Prozessverantwortung (Modellierer oder Administrator); bis dahin läuft die Instanz sicher auf ihrer Version weiter.`,
  }),
  // Startwerte sind Datenschreibungen: Wer sie setzen darf, entscheidet der
  // Kern wie bei einer direkten Datenkorrektur. ``elements`` sind die Namen.
  "M4.start-value-refused": (p) => ({
    text: `Die Startwerte für „${p.elements}“ kannst du nicht setzen – sie gehören zu keinem Schritt, den du gerade bearbeitest.`,
    hint: "Fehlende Pflichtdaten einer neuen Version trägt die Prozessverantwortung (Modellierer oder Administrator) bei der Migration nach, mit einem Anlass. Bis dahin läuft die Instanz sicher auf ihrer Version weiter.",
  }),
  // --- Ziel-Pruefung der Webhooks (Regel I6, SSRF) -----------------------
  // Der Kern bleibt sprachneutral; formuliert wird hier, wie bei jedem Befund.
  // Laufzeit: Die Engine lehnt eine Aktion ab (409). Bis 1.28.0 kam
  // nur der englische Text, etwa „activity 'act_1' is already claimed by
  // 'a-tom' (W1)“. ``step`` ist der Schrittname, ``agent`` eine Agenten-ID.
  "EX.not-allowed": () => ({ text: "Das ist im aktuellen Zustand des Vorgangs nicht möglich." }),
  // Externe Aufgaben (Worker-Schnittstelle /v1/external-tasks): Sperre und
  // Zustand der Aufgabe, gemeldete Ausgaben. ``name`` ist der gemeldete
  // Variablenname, ``step`` der Schrittname.
  "ET.not-locked": (p) => ({
    text: `Die externe Aufgabe ist nicht gesperrt (${EXTERNAL_TASK_STATE_NAMES[p.state] || p.state || "anderer Zustand"}).`,
    hint: "Sie muss zuerst abgeholt werden (fetch-and-lock); erst dann lässt sie sich melden.",
  }),
  "ET.locked-by-other": () => ({
    text: "Die externe Aufgabe ist von einem anderen Worker gesperrt.",
    hint: "Nur der Worker, der sie abgeholt hat, kann sie melden, verlängern oder freigeben.",
  }),
  "ET.lock-expired": () => ({
    text: "Die Sperre der externen Aufgabe ist abgelaufen – die Meldung wurde nicht übernommen.",
    hint: "Die Aufgabe erneut abholen; inzwischen kann sie ein anderer Worker übernommen haben.",
  }),
  "ET.instance-gone": () => ({ text: "Den Vorgang dieser externen Aufgabe gibt es nicht mehr." }),
  "ET.output-not-writable": (p) => ({
    text: `„${p.name}“ ist keine Ausgabe, die ${stepOf(p)} schreiben darf.`,
    hint: "Nur Datenelemente, die der Schritt schreibt (oder Parameter seiner Dienst-Vorlage), lassen sich melden.",
  }),
  "ET.output-unknown": (p) => ({ text: `Zur Ausgabe „${p.name}“ gibt es kein Datenelement.` }),
  "ET.output-type": (p) => ({ text: `Der Wert für „${p.name}“ passt nicht zum Typ ${typeName(p.type)}.` }),
  "ET.output-not-record": (p) => ({ text: `„${p.name}“ muss als Datensatz (JSON-Objekt) gemeldet werden.` }),
  "ET.no-connector": () => ({ text: "Zum Zurückschreiben ist kein Connector eingerichtet – die Meldung wurde nicht übernommen." }),
  "EX.not-released": () => ({
    text: "Nur ein freigegebener Prozess lässt sich starten.",
    hint: "Den Entwurf freigeben oder als Prüfinstanz starten.",
  }),
  "EX.automatic": (p) => ({ text: `${stepOf(p)} ist ein automatischer Schritt – ihn übernimmt niemand von Hand.` }),
  "EX.not-ready": (p) => ({
    text: `${stepOf(p)} ist gerade nicht zu bearbeiten – der Vorgang steht an anderer Stelle.`,
    hint: "Die Ansicht aktualisieren; vermutlich hat jemand anderes den Schritt schon erledigt.",
  }),
  "EX.claimed-by-other": (p) => ({
    text: `${stepOf(p)} hat bereits ${p.agent ? agentNameOf(p.agent) : "jemand anderes"} übernommen.`,
    hint: "Abschließen oder zurücklegen kann nur, wer den Schritt übernommen hat.",
  }),
  // ``reason`` "four-eyes": die Person hat die Rolle, hat aber ``other_step``
  // erledigt, und die Regel des Schritts schließt genau das aus. Ohne den
  // Grund las sie nur „nicht zuständig“ und verstand nicht, warum.
  "EX.not-eligible": (p) => (p.reason === "four-eyes"
    ? {
      // ``action`` nennt die abgelehnte Handlung; ohne sie (aelterer Server)
      // bleibt das neutrale „bearbeiten“ -- „uebernehmen“ war bei einem
      // abgelehnten Abschluss falsch.
      text: `${stepOf(p)} darfst du nicht ${p.action === "claim" ? "übernehmen" : p.action === "complete" ? "abschließen" : "bearbeiten"}: Du hast ${p.other_step ? `„${p.other_step}“` : "einen früheren Schritt"} erledigt, und hier gilt das Vier-Augen-Prinzip – eine andere Person muss diesen Schritt erledigen.`,
      hint: "Der Schritt bleibt für die übrigen Zuständigen in der Arbeitsliste. Die Regel gilt auch in Vertretung und lässt sich nicht per Aufsicht übergehen.",
    }
    : { text: `Für ${stepOf(p)} bist du nicht zuständig.` }),
  "EX.failed": (p) => ({
    text: `${stepOf(p)} ist als gescheitert gemeldet und wartet auf den Wiederanlauf.`,
    hint: "Erst den Wiederanlauf auslösen, dann weiterarbeiten.",
  }),
  "EX.not-claimed": (p) => ({ text: `${stepOf(p)} hat niemand übernommen – es gibt nichts zurückzulegen.` }),
  "EX.suspended-by-other": (p) => ({ text: `${stepOf(p)} hat eine andere Person angehalten.` }),
  "EX.not-suspended": (p) => ({ text: `${stepOf(p)} ist nicht angehalten.` }),
  "EX.owner-only": (p) => ({ text: `Das darf bei ${stepOf(p)} nur, wer den Schritt übernommen hat.` }),
  "EX.suspended": (p) => ({ text: `${stepOf(p)} ist angehalten – bitte zuerst fortsetzen.` }),
  "EX.not-failed": (p) => ({ text: `${stepOf(p)} ist nicht als gescheitert gemeldet.` }),
  "EX.loop-broken": () => ({
    text: "Eine Schleife wiederholt sich ohne Arbeit dazwischen – das Modell ist nicht sauber geschachtelt.",
    hint: "Das Schema in einer neuen Revision korrigieren und den Vorgang migrieren.",
  }),
  "EX.no-decision": () => ({ text: "Eine Entscheidung hat keine Regel, nach der sie verzweigt." }),
  "EX.value-missing": (p) => ({
    text: `Für die Entscheidung fehlt der Wert „${p.element}“.`,
    hint: "Den Wert im Schritt davor setzen.",
  }),
  "EX.no-branch": (p) => ({ text: `Für den Wert von „${p.element}“ passt kein Zweig der Entscheidung.` }),
  "EX.follow-up-condition": () => ({
    text: "Die Bedingung eines Folgeprozesses lässt sich nicht auswerten.",
    hint: "Bitte die Daten des Vorgangs prüfen – etwa ein leerer Wert, ein sehr langer Text oder Text an der Stelle einer Zahl. Passt die Bedingung nicht zu den Daten, muss das Modell in einer neuen Revision korrigiert werden.",
  }),
  "EX.target-missing": () => ({ text: "Ein Teil- oder Folgeprozess ist nicht (mehr) vorhanden." }),
  "EX.not-running": () => ({ text: "Der Vorgang läuft nicht mehr." }),
  "EX.unknown-step": () => ({ text: "Diesen Schritt gibt es im Vorgang nicht." }),
  "EX.not-activity": (p) => ({ text: `${stepOf(p)} ist kein Aufgaben-Schritt.` }),
  // BPMN-Import: vorher roh „unsupported BPMN element 'inclusiveGateway'“.
  "BPMN.invalid": () => ({ text: "Die BPMN-Datei lässt sich nicht übernehmen." }),
  "BPMN.no-process": () => ({ text: "Die Datei enthält keinen Prozess (<process>)." }),
  // ``section``/``location`` (seit 2026-10) nennen bei einem falschen Wert die
  // Stelle, etwa service_bindings / act_1.retry_backoff_ms.
  "BPMN.bad-extension": (p) => ({
    text: p.section
      ? `Die ProcWorks-Zusatzdaten in der Datei sind beschädigt: falscher Wert bei „${p.section}“ (${p.location || p.section}).`
      : "Die ProcWorks-Zusatzdaten in der Datei sind beschädigt.",
    hint: "Die Datei ohne den Block <extensionElements> importieren oder neu exportieren.",
  }),
  "BPMN.invalid-xml": () => ({
    text: "Die Datei ist kein gültiges XML.",
    hint: "Ist es wirklich die .bpmn-Datei aus dem Modellierwerkzeug?",
  }),
  "BPMN.dtd-not-allowed": () => ({
    text: "Die Datei enthält eine Dokumenttyp-Angabe (<!DOCTYPE …>) – solche Dateien übernimmt der Import nicht.",
    hint: "Eine BPMN-Datei braucht diese Angabe nicht. Bitte die Datei im Modellierwerkzeug neu als BPMN 2.0 exportieren oder den Block <!DOCTYPE …> am Dateianfang entfernen.",
  }),
  "BPMN.too-large": (p) => ({
    text: `Der Prozess in der Datei ist zu groß für den Import: ${Number(p.count).toLocaleString("de-DE")} ${p.kind === "flows" ? "Pfeile" : "Schritte, Gateways und Ereignisse"}, möglich sind höchstens ${Number(p.limit).toLocaleString("de-DE")}.`,
    hint: "Bitte den Prozess im Modellierwerkzeug in mehrere Prozesse aufteilen, einzeln importieren und in ProcWorks als Teilprozesse verbinden.",
  }),
  "BPMN.flow-incomplete": () => ({ text: "Ein Pfeil (sequenceFlow) hat keinen Anfang oder kein Ziel." }),
  "BPMN.missing-id": (p) => ({ text: `Ein Element <${p.element}> hat keine ID.` }),
  "BPMN.bad-id": (p) => ({
    text: `Die Datei enthält eine Kennung, die ProcWorks nicht übernimmt: „${p.id}“ (${BPMN_ID_KINDS[p.kind] || "Element"}). ${idProblemText(p)}`,
    hint: p.kind === "schema"
      ? "Eine andere Kennung für das neue Modell wählen oder das Feld leer lassen."
      : "Die ID im Modellierwerkzeug ändern und die Datei neu exportieren. Namen und Beschriftungen dürfen alle Zeichen enthalten.",
  }),
  // ``step`` nur, wenn die Angabe an einem Schritt, Ereignis oder Pfeil steht.
  "BPMN.unsupported": (p) => p.step ? ({
    text: `Bei „${p.step}“ steht in der Datei eine Angabe zum Ablauf, die ProcWorks nicht übernehmen kann: ${bpmnElementName(p.element)}.`,
    hint: `Ohne sie liefe der Vorgang anders als gezeichnet, deshalb wird nichts importiert. ${bpmnDetailAdvice(p.element)} Danach die Datei neu exportieren.`,
  }) : ({
    text: `ProcWorks übernimmt das Element „${bpmnElementName(p.element)}“ nicht.`,
    hint: "Unterstützt werden Start, Ende, Aufgaben sowie exklusive (XOR) und parallele (UND) Gateways in sauberer Blockstruktur."
      + (BPMN_SUBPROCESS_TAGS.has(p.element)
        ? " Stattdessen eine Aufgabe zeichnen und sie nach dem Import in ProcWorks in einen Subprozess umwandeln."
        : ""),
  }),
  "BPMN.mixed-gateway": () => ({
    text: "Ein Gateway verzweigt und führt zugleich zusammen.",
    hint: "In zwei Gateways aufteilen: eines führt zusammen, das nächste verzweigt.",
  }),
  // Das Modell speichert den Ruecksprung nicht, es paart Anfang und Ende nach
  // der Schachtelung -- ueberkreuzte Schleifen haetten dort ein anderes Ziel.
  "BPMN.crossed-loops": (p) => ({
    text: p.from && p.to
      ? `Zwei Schleifen in der Datei überkreuzen sich. Betroffen ist der Rücksprung von „${p.from}“ zurück zu „${p.to}“.`
      : "Zwei Schleifen in der Datei überkreuzen sich.",
    hint: "Schleifen dürfen aufeinander folgen oder ganz ineinander liegen: Die zuletzt begonnene Schleife endet zuerst. Bitte die Rücksprung-Pfeile im Modellierwerkzeug so berichtigen und die Datei neu exportieren.",
  }),
  // Schwellen sind halboffen: der Grenzwert gehoert immer zum oberen Zweig.
  // „>“/„<=“ legen ihn in den unteren -- der Import rechnet bewusst nicht um.
  "BPMN.condition-operator": (p) => ({
    text: `Die Bedingung „${p.condition}“ auf dem Weg zu ${stepOf(p, "einem Zweig")} kann der Import nicht als Schwelle übernehmen.`,
    hint: "Verstanden werden „Merkmal < Zahl“, „Zahl <= Merkmal < Zahl“ und „Merkmal >= Zahl“ – der Grenzwert gehört dabei immer zum oberen Zweig. Bitte die Bedingungen im Ursprungswerkzeug so umschreiben (aus „> 1000“ / „<= 1000“ wird „>= 1000“ / „< 1000“) und prüfen, ob genau der Grenzwert danach im richtigen Zweig landet.",
  }),
  "BPMN.condition-gap": (p) => ({
    text: `Die Bedingungen der Verzweigung über „${p.element}“ lassen eine Lücke: Werte ${thresholdRange(p)} führen in keinen Zweig (ab ${stepOf(p, "einem Zweig")}).`,
    hint: "Jeder Wert muss genau einen Zweig treffen: Die Obergrenze eines Zweigs ist die Untergrenze des nächsten, etwa „< 1000“, „1000 <= … < 2000“, „>= 2000“.",
  }),
  "BPMN.condition-empty": (p) => ({
    text: `Die Bedingung auf dem Weg zu ${stepOf(p, "einem Zweig")} lässt keinen Wert zu: Die Untergrenze ${p.from} liegt nicht unter der Obergrenze ${p.to}.`,
    hint: p.from === p.to
      ? "Unter- und Obergrenze sind gleich – der Bereich ist leer. Jeder Wert muss genau einen Zweig treffen: Die Obergrenze eines Zweigs ist die Untergrenze des nächsten."
      : `Vermutlich sind die Grenzen vertauscht – richtig wäre etwa „${p.to} <= ${p.element} < ${p.from}“. Jeder Wert muss genau einen Zweig treffen.`,
  }),
  "BPMN.condition-overlap": (p) => ({
    text: `Die Bedingungen der Verzweigung über „${p.element}“ überschneiden sich: Werte ${thresholdRange(p)} passen zu mehreren Zweigen (ab ${stepOf(p, "einem Zweig")}).`,
    hint: "Jeder Wert muss genau einen Zweig treffen: Die Obergrenze eines Zweigs ist die Untergrenze des nächsten, etwa „< 1000“, „1000 <= … < 2000“, „>= 2000“.",
  }),
  "WH.egress-locked": () => ({
    text: "Auf dieser Instanz sind ausgehende Verbindungen gesperrt.",
    hint: "Der Probelauf zeigt trotzdem, was gesendet würde.",
  }),
  "WH.scheme": (p) => ({
    text: p.scheme
      ? `Die Adresse beginnt mit „${p.scheme}“ – gebraucht wird eine Web-Adresse.`
      : "Der Adresse fehlt der Anfang – gebraucht wird eine vollständige Web-Adresse.",
    hint: "Bitte „https://“ voranstellen, z. B. „https://ziel.example/eingang“ (http:// nur, wenn diese Instanz unverschlüsselt senden darf).",
  }),
  "WH.https-required": () => ({
    text: "Die Adresse beginnt mit „http“ – diese Instanz sendet nur verschlüsselt.",
    hint: "Bitte eine Adresse mit „https“ angeben.",
  }),
  "WH.unreadable-address": () => ({
    text: "Die Adresse ist nicht lesbar – der Teil mit dem Servernamen ist kein gültiger Name und keine gültige IP-Adresse.",
    hint: "Bitte auf Tippfehler prüfen: doppelte Punkte, Leer- oder Sonderzeichen. Eckige Klammern gehören nur um eine IPv6-Adresse. Beispiel: „https://ziel.example/eingang“.",
  }),
  "WH.no-host": () => ({ text: "Die Adresse nennt keinen Server." }),
  "WH.credentials": () => ({
    text: "Die Adresse darf keine Zugangsdaten enthalten.",
    hint: "Ein Secret wird serverseitig hinterlegt und als Referenz angegeben.",
  }),
  "WH.port": () => ({ text: "Die Adresse hat keinen gültigen Port." }),
  "WH.secret-ref": () => ({
    text: "Diese Secret-Referenz ist nicht zulässig.",
    hint: "Als Signatur-Secret gilt nur eine Umgebungsvariable, deren Name auf „_SECRET“ endet (z. B. WEBHOOK_SECRET) oder mit PROCWORKS_WEBHOOK_SECRET_ bzw. PROCWORKS_PUSH_SECRET_ beginnt – oder die die Administration ausdrücklich freigegeben hat (PROCWORKS_SECRET_REFS).",
  }),
  "WH.not-allow-listed": (p) => ({
    text: `„${p.host}“ steht nicht auf der Freigabeliste dieser Instanz.`,
    hint: "Die Liste pflegt die Administration (PROCWORKS_WEBHOOK_ALLOWLIST).",
  }),
  "WH.no-resolve": (p) => ({
    text: `Der Name „${p.host}“ lässt sich nicht auflösen.`,
    hint: "Tippfehler, oder der Name existiert nur im internen Netz.",
  }),
  "WH.internal-address": (p) => ({
    text: `„${p.host}“ zeigt auf eine interne Adresse – solche Ziele sind nicht zulässig.`,
    hint: "Das verhindert, dass ein Modell nach innen telefoniert (SSRF-Schutz).",
  }),
  // Nur im Probelauf: Auf einer gesperrten Instanz wird kein Name aufgeloest,
  // das Ziel ist also weder zugelassen noch abgelehnt.
  "WH.lookup-locked": (p) => ({
    text: `Der Servername „${p.host}“ wird hier nicht aufgelöst, weil ausgehende Verbindungen auf dieser Instanz gesperrt sind.`,
    hint: "Die Zielprüfung lässt sich mit einer IP-Adresse zeigen: Eine interne wie http://10.0.0.5/ wird abgelehnt, eine öffentliche zugelassen.",
  }),

  // --- Rückschreiben in externe Systeme (Abschluss externer Aufgaben) ------
  "DAL.no-row": () => ({
    text: "Im externen System gibt es keinen Datensatz zu diesem Schlüssel – der Wert wurde nicht gespeichert.",
    hint: "Den Schlüssel im Vorgang prüfen; die Aufgabe bleibt offen und kann erneut gemeldet werden.",
  }),
  "DAL.many-rows": () => ({
    text: "Zu diesem Schlüssel gibt es im externen System mehrere Datensätze – es wurde weder gelesen noch geschrieben.",
    hint: "Die Schlüsselspalte der Bindung muss eindeutig sein.",
  }),
  "DAL.row-count-unknown": () => ({
    text: "Das externe System meldet nicht, ob der Wert gespeichert wurde – der Abschluss gilt deshalb als fehlgeschlagen.",
  }),
  // Tabellen- und Spaltennamen externer Zugriffe: dieselbe Pruefung beim
  // Modellieren (mit ``element``), beim Testlesen und bei der Spaltenabfrage.
  "DAL.unsafe-name": (p) => ({
    text: p.element
      ? `„${p.name}“ ist als Tabellen- oder Spaltenname für „${nm(p.element)}“ nicht zulässig.`
      : `„${p.name || ""}“ ist als Tabellen- oder Spaltenname nicht zulässig.`,
    hint: "Erlaubt sind Buchstaben, Ziffern und Unterstrich; eine Tabelle darf ein Schema nennen (schema.tabelle).",
  }),
  "DAL.system-entity": (p) => ({
    text: p.element
      ? `„${p.name}“ ist eine Systemtabelle der Datenbank – „${nm(p.element)}“ kann sie nicht lesen oder schreiben.`
      : `„${p.name || ""}“ ist eine Systemtabelle der Datenbank – sie wird nie gelesen.`,
    hint: "Eine fachliche Tabelle aus der Liste des Connectors wählen.",
  }),
  // Der Connector zeigt auf die Datenbank, in der ProcWorks selbst speichert:
  // dessen eigene Tabellen (Logins, Sitzungen, Vorgänge ...) sind keine
  // Fachdaten und über keinen Connector erreichbar.
  "DAL.own-table": (p) => ({
    text: `„${p.name || ""}“ ist eine Tabelle von ProcWorks selbst – über einen Connector wird sie nie gelesen oder geschrieben.`,
    hint: "Dieser Connector zeigt auf die Datenbank, in der ProcWorks seine eigenen Daten speichert. Bitte eine fachliche Tabelle aus der Liste des Connectors wählen.",
  }),
  // Fehlgeschlagener Zugriff auf ein angebundenes System (502). Die Antwort
  // nennt weder dessen Adresse noch dessen eigenen Fehlertext -- beides steht
  // nur im Server-Protokoll.
  "DAL.redirect": (p) => ({
    text: `Das angebundene System hat auf eine andere Adresse verwiesen (Weiterleitung, HTTP ${p.status}) – ProcWorks folgt ihr nicht, damit die Zugangsdaten nicht an ein fremdes Ziel gehen.`,
    hint: "Bitte die Administration bitten, beim Connector die endgültige Adresse des Systems einzutragen.",
  }),
  "DAL.http-status": (p) => ({
    text: `Das angebundene System hat die Anfrage mit einem Fehler beantwortet (HTTP ${p.status}).`,
    hint: "Bitte Tabelle und Schlüssel prüfen. Die Einzelheiten der Antwort stehen im Server-Protokoll.",
  }),
  "DAL.egress-locked": () => ({
    text: "Auf dieser Instanz sind ausgehende Verbindungen gesperrt – das angebundene System wird nicht abgefragt.",
    hint: "Die Sperre hebt die Administration in der Serverkonfiguration auf.",
  }),
  "DAL.https-required": () => ({
    text: "Dieser Server verbindet sich nur verschlüsselt (https) – für das angebundene System ist eine Adresse mit „http“ hinterlegt, es wird nicht abgefragt.",
    hint: "Bitte die Administration bitten, beim Connector eine Adresse mit „https“ einzutragen.",
  }),
  "DAL.unusable-address": () => ({
    text: "Die für das angebundene System hinterlegte Adresse ist unbrauchbar – es wird nicht abgefragt.",
    hint: "Bitte die Administration bitten, die Adresse des Connectors in der Serverkonfiguration zu berichtigen.",
  }),
  "DAL.response-too-large": (p) => ({
    text: `Die Antwort des angebundenen Systems ist zu groß (mehr als ${mebibytesLabel(p.limit)}).`,
    hint: "Bitte die Abfrage über einen Filter enger fassen.",
  }),
  "DAL.system-failed": (p) => ({
    text: `Das angebundene System hat nicht geantwortet oder den Zugriff abgelehnt (${p.error}).`,
    hint: "Bitte Tabelle und Verbindung prüfen und es später erneut versuchen.",
  }),
  "DAL.unreadable-answer": () => ({
    text: "Das angebundene System hat geantwortet, ProcWorks kann den Inhalt der Antwort aber nicht verarbeiten.",
    hint: "Bitte die Administration bitten, beim Connector die Adresse und die Antwort des Systems zu prüfen.",
  }),
  // Serverausfall (kein fetch, oder 502/503/504 des Proxys ohne Rumpf des
  // Kerns; ``unreachableError`` in client.js). ``status`` 0 = keine Antwort.
  // Nur im Client: ``request`` setzt diesen Code, wenn der Kern eine
  // angemeldete Sitzung mit 401 beendet hat (``expireSession``).
  "AUTH.session-expired": () => ({
    text: "Ihre Sitzung ist abgelaufen – bitte erneut anmelden.",
    hint: "Was nach dem Ablauf abgeschickt wurde, ist nicht gespeichert.",
  }),
  // Nur im Client: Es gibt eine Anmeldung, aber der Server nennt die Person
  // dazu gerade nicht (Ausfall, kein 401; ``showStartPending`` in app.js).
  "AUTH.sign-in-unconfirmed": () => ({
    text: "Der Server kann Ihre Anmeldung gerade nicht bestätigen.",
    hint: "Sie müssen sich nicht noch einmal anmelden.",
  }),
  // Passwortwechsel: Die Sitzung gilt, nur das eingegebene aktuelle Passwort
  // stimmt nicht (401 mit Code; ohne Code ist die 401 ein Sitzungsende).
  "AUTH.wrong-current-password": () => ({
    text: "Aktuelles Passwort ist falsch.",
  }),
  // Passwortwechsel voruebergehend gesperrt: zu viele falsche Eingaben des
  // aktuellen Passworts, gebremst wie die Anmeldung. ``seconds`` ist die
  // verbleibende Wartezeit. Die Sitzung gilt weiter (429, kein Sitzungsende).
  // Gezaehlt wird je Sitzung: Wer sich neu anmeldet, auch nach einem
  // Zuruecksetzen durch die Administration, ist nicht mehr gesperrt.
  "AUTH.change-throttled": (p) => ({
    text: `Zu viele Fehlversuche mit dem aktuellen Passwort – bitte ${waitText(p.seconds)} erneut versuchen.`,
    hint: "Passwort vergessen? Ein Administrator kann es unter Administration → Benutzer zurücksetzen.",
  }),
  // Zwei Anfragen derselben Sitzung zugleich (Doppelklick): Die zweite wird
  // weder geprueft noch gezaehlt, die erste antwortet gleich.
  "AUTH.change-in-progress": () => ({
    text: "Der Passwortwechsel wird gerade geprüft.",
    hint: "Bitte einen Augenblick warten.",
  }),
  // Obergrenzen fuer Login-Name und Passwort: Der Kern lehnt laengere Werte
  // ab, bevor er irgendetwas prueft. ``field`` nennt das Feld der Anfrage
  // (``password`` der Anmeldung, ``current_password``/``new_password`` des
  // Passwortwechsels); der Wert selbst kommt nie zurueck.
  "AUTH.login-too-long": (p) => ({
    text: `Der Login-Name ist zu lang${lengthLimitText(p.max)}.`,
    hint: "Bitte die Eingabe prüfen – vermutlich ist etwas anderes in das Feld geraten.",
  }),
  "AUTH.password-too-long": (p) => ({
    text: `${{ current_password: "Das aktuelle Passwort", new_password: "Das neue Passwort" }[p.field] || "Das Passwort"} ist zu lang${lengthLimitText(p.max)}.`,
    hint: p.field === "new_password"
      ? "Bitte ein kürzeres Passwort wählen – auch ein Satz aus mehreren Wörtern passt bequem hinein."
      : "Bitte die Eingabe prüfen – vermutlich ist etwas anderes in das Feld geraten.",
  }),
  "NET.unreachable": (p) => ({
    text: "Server nicht erreichbar – Daten konnten nicht geladen oder gespeichert werden.",
    hint: p.status === 0
      ? `Keine Antwort von ${p.base || "der API"}. Läuft der Server, und stimmt die API-Adresse unten in der Seitenleiste?`
      : "Bitte gleich noch einmal versuchen. Die offene Ansicht lädt neu, sobald der Server wieder antwortet.",
  }),
  // Nur im Client: Eine Sicht ist an einem Fehler der Oberflaeche gescheitert
  // (``showViewFailure`` in app.js) -- der Server hat nichts abgelehnt.
  "UI.view-failed": () => ({
    text: "Diese Ansicht konnte nicht angezeigt werden – das ist ein Fehler der Anwendung, gespeicherte Daten sind nicht betroffen.",
    hint: "Die übrigen Ansichten lassen sich weiter benutzen. Bitte erneut anzeigen oder die Seite neu laden; bleibt der Fehler, die technische Angabe unten der Administration melden.",
  }),
  // Begruendungspflicht (gemeinsamer Code; ``what`` nennt die Aktion). Der
  // Text erklaert zugleich den Anlass im Begruendungsdialog eines
  // Aufsichtseingriffs (``supervisionReasonText`` in execution.js).
  "REQ.reason-required": (p) => ({
    text: p.what === "supervision"
      ? "Dieser Login ist keinem Bearbeiter zugeordnet. Der Schritt wird an der Bearbeiterregel vorbei abgeschlossen (Aufsichtseingriff) – bitte eine Begründung angeben, sie wird im Verlauf festgehalten."
      : p.what === "fail"
      ? "Bitte eine Begründung angeben – sie steht im Verlauf des Vorgangs und sagt der Prozessverantwortung, was zu tun ist."
      : p.what === "suspend"
      ? "Bitte einen Grund für das Anhalten angeben – er steht im Verlauf des Vorgangs und sagt allen Beteiligten, warum die Aufgabe ruht."
      : p.what === "adhoc"
        ? "Bitte einen Anlass angeben – er wird mit deinem Namen im Verlauf des Vorgangs festgehalten."
        : p.what === "migration"
          ? "Dieser Wechsel der Version ist ein Aufsichtseingriff (zurück auf eine ältere oder auf eine andere Version). Bitte einen Anlass angeben – er wird mit deinem Namen im Verlauf des Vorgangs festgehalten."
        : p.what === "migration-data"
          ? "Startwerte sind eine Datenkorrektur außerhalb eines Schritts (Aufsichtseingriff). Bitte einen Anlass angeben – er wird mit deinem Namen und den gesetzten Werten im Verlauf des Vorgangs festgehalten."
        : p.what === "automatic"
          ? "Dieser Schritt ist automatisch. Bitte eine Begründung angeben, warum er von Hand abgeschlossen wird – sie wird im Verlauf festgehalten."
          : "Bitte eine Begründung angeben – sie wird im Verlauf festgehalten.",
    hint: "Leerzeichen und unsichtbare Zeichen allein zählen nicht.",
  }),
  "ABS.no-time-zone": (p) => ({
    text: `${p.field === "end_at" ? "Das Ende" : "Der Beginn"} der Abwesenheit braucht eine Zeitzone (etwa „Z“ oder „+02:00“).`,
  }),
  "REQ.nul-character": () => ({
    text: "Die Eingabe enthält ein unzulässiges Steuerzeichen (NUL) – gespeichert wurde nichts.",
    hint: "Den Text erneut eintippen statt ihn einzufügen, oder das Zeichen aus der Quelle entfernen.",
  }),
  "SUP.four-eyes": (p) => ({
    text: `„${p.step}“ lässt sich nicht als Aufsicht abschließen: Für „${p.dependants}“ gilt das Vier-Augen-Prinzip – dort darf nicht dieselbe Person arbeiten, die „${p.step}“ erledigt hat. Ohne Bearbeiter lässt sich diese Trennung nicht nachweisen.`,
    // Kein Rat zur Vertretung: Auch eine Vertretung darf den Folgeschritt nicht
    // bekommen, wenn sie diesen Schritt erledigt – sie ist kein Weg um die Regel.
    hint: "Den Schritt von einer zuständigen Person erledigen lassen; den späteren Schritt übernimmt dann jemand anderes. Die Regel lässt sich nicht per Aufsicht übergehen.",
  }),
  "SUP.performer-needed": (p) => ({
    text: `„${p.step}“ lässt sich nicht als Aufsicht ohne Bearbeiter abschließen: „${p.dependants}“ bestimmt den Bearbeiter aus der Person, die diesen Schritt erledigt – danach wäre dort niemand zuständig.`,
    hint: "Den Schritt von einer zuständigen Person erledigen lassen, etwa nach einer Vertretungsregel.",
  }),
  // Anker der Audit-Pruefkette (``POST /admin/audit-chain/anchor``): Er
  // bestaetigt nur Verzweigungen aus gleichzeitigem Schreiben und mehrdeutige
  // Eintraege frueherer Versionen, nie Defekte.
  "AUD.chain-defective": (p) => ({
    text: `Die Prüfkette des Verlaufs hat ${countLabel(Number(p.defects) || 1, "Defekt", "Defekte")} – ein Anker würde sie verdecken und wurde nicht gesetzt.`,
    hint: "Die Prüfung (/admin/audit-chain) nennt die betroffenen Ereignisse. Eine Sicherung vergleichen und die Betreuung des Servers informieren.",
  }),
  "AUD.chain-nothing-open": () => ({
    text: "Die Prüfkette des Verlaufs hat nichts Offenes (keine historische Verzweigung, keinen mehrdeutigen Eintrag) – ein Anker ist nicht nötig.",
  }),
  "DB.unavailable": () => ({
    text: "Die Datenbank ist gerade nicht erreichbar – ausgeführt wurde nichts.",
    hint: "Bitte in einigen Sekunden noch einmal versuchen. Hält das an, die Betreuung des Servers informieren.",
  }),
  // Verbindung waehrend des Commits abgebrochen: Der Server kann die
  // Aenderung trotzdem gespeichert haben -- deshalb kein Rat zur Wiederholung.
  "DB.outcome-unknown": () => ({
    text: "Die Verbindung zur Datenbank ist beim Speichern abgebrochen – ob die Änderung gespeichert wurde, ist unklar.",
    hint: "Bitte die Ansicht neu laden und prüfen, ob die Änderung angekommen ist, bevor du sie wiederholst. Sonst entsteht sie womöglich doppelt.",
  }),
  "DB.unexpected": () => ({
    text: "Die Datenbank hat die Änderung mit einem unerwarteten Fehler abgelehnt – gespeichert wurde nichts.",
    hint: "Bitte die Ansicht neu laden. Tritt der Fehler wieder auf, die Betreuung des Servers informieren (Einzelheiten stehen im Protokoll der API).",
  }),
  "DB.conflict": (p) => ({
    text: `${p.kind === "schema" ? "Das Modell" : p.kind === "org" ? "Die Organisation" : "Der Vorgang"} wurde inzwischen von jemand anderem geändert – gespeichert wurde nichts.`,
    hint: "Bitte die Ansicht neu laden und die Aktion dann wiederholen.",
  }),
  "REQ.lone-surrogate": () => ({
    text: "Die Eingabe enthält ein unvollständiges Sonderzeichen (eine halbe UTF-16-Zeichenfolge) – gespeichert wurde nichts.",
    hint: "Das Zeichen (oft ein Emoji) erneut eingeben; ein angebundenes System muss Zeichen außerhalb der Grundebene als vollständiges Paar senden.",
  }),
  "REQ.invalid-encoding": () => ({
    text: "Die Anfrage enthält ungültig kodierten Text (kein gültiges UTF-8) – gespeichert wurde nichts.",
    hint: "Den Text erneut eingeben statt ihn einzufügen; ein angebundenes System muss seine Anfragen als gültiges UTF-8 senden.",
  }),
  // ``limit_bytes`` fehlt, wenn nicht der Kern, sondern ein fremder Proxy die
  // Anfrage mit einer Seite statt mit JSON abgelehnt hat (``request``).
  "REQ.too-large": (p) => ({
    text: p.limit_bytes
      ? `Die Anfrage ist zu groß – der Server nimmt höchstens ${mebibytesLabel(p.limit_bytes)} je Anfrage an. Gespeichert wurde nichts.`
      : "Die Anfrage ist zu groß für den Server – gespeichert wurde nichts.",
    hint: p.limit_bytes
      ? "Eine BPMN-Datei vor dem Import verkleinern (zum Beispiel ohne eingebettete Dokumentation exportieren) oder das Modell in Teilprozesse aufteilen. Wenn so große Anfragen nötig sind, kann die Administration die Grenze anheben (PROCWORKS_MAX_BODY_BYTES)."
      : "Eine BPMN-Datei vor dem Import verkleinern (zum Beispiel ohne eingebettete Dokumentation exportieren) oder das Modell in Teilprozesse aufteilen. Wenn so große Anfragen nötig sind, kann die Administration die Grenze des Servers anheben.",
  }),
  // Der Server ist gerade ausgelastet (503); ``busy_with`` nennt, womit:
  // ``large_requests`` trifft in der Oberflaeche nur den Import grosser Dateien,
  // ``simulations`` jede Simulation, wie klein ihre Anfrage auch ist,
  // ``password_checks`` Anmeldung, Passwortwechsel und die Benutzerverwaltung. Ein
  // unbekannter oder fehlender Wert (aelterer Server) zeigt den allgemeinen Text.
  "REQ.busy": (p) => (p.busy_with === "password_checks"
    ? {
      text: "Der Server ist gerade stark ausgelastet – bitte in ein paar Sekunden erneut versuchen.",
      hint: "Geprüft und geändert wurde nichts, der Versuch zählt nicht als Fehlversuch. Hält das an, die Betreuung des Servers informieren.",
    }
    : p.busy_with === "simulations"
    ? {
      text: "Der Server rechnet gerade zu viele Simulationen gleichzeitig – deine wurde nicht ausgeführt.",
      hint: "Bitte in einigen Sekunden noch einmal starten; alles andere lässt sich weiter bedienen. Hält das an, die Betreuung des Servers informieren.",
    }
    : {
      text: "Der Server nimmt gerade zu viele große Anfragen gleichzeitig entgegen – ausgeführt wurde nichts.",
      hint: "Bitte in einigen Sekunden noch einmal versuchen. Hält das an, die Betreuung des Servers informieren.",
    }),
  // Ein grosser Rumpf kam nicht rechtzeitig vollstaendig an (400); wie oben
  // trifft es in der Oberflaeche nur den Import grosser Dateien.
  "REQ.too-slow": () => ({
    text: "Die Anfrage ist zu langsam beim Server angekommen – ausgeführt wurde nichts.",
    hint: "Bitte die Verbindung prüfen und es noch einmal versuchen. Bei einer großen BPMN-Datei hilft es auch, sie vor dem Import zu verkleinern.",
  }),
  // Nur im Client: ``describeError`` setzt diesen Code fuer eine Zahl, die der
  // Kern als zu gross (``le``) oder zu klein (``ge``) ablehnt.
  "REQ.trailing-slash": () => ({
    text: "Diese Adresse der Schnittstelle gibt es nicht – Adressen enden ohne Schrägstrich.",
    hint: "Ein angebundenes System ruft dieselbe Adresse ohne den letzten Schrägstrich auf.",
  }),
  "REQ.out-of-range": (p) => ({
    text: p.le !== undefined
      ? `Der Wert ${p.value} ist zu groß – möglich ist höchstens ${p.le}.`
      : `Der Wert ${p.value} ist zu klein – möglich ist mindestens ${p.ge}.`,
    hint: "Bitte die Zahl anpassen und die Aktion wiederholen.",
  }),
  "REQ.too-deep": (p) => ({
    text: `Die Anfrage ist zu tief verschachtelt (mehr als ${p.max_depth} Ebenen) – gespeichert wurde nichts.`,
    hint: "Bei der Bedienung der Oberfläche kommt das nicht vor; ein angebundenes System muss seine Daten flacher senden.",
  }),
  "LIC.time-unsigned": () => ({
    text: "Eine frei angegebene Zeit übernimmt die Lizenzprüfung nicht – die Lizenzuhr wurde nicht verändert.",
    hint: "Ein verlässlicher Zeitstand entsteht nur aus einer signierten Lizenz (Aktivieren). Ohne Zeitangabe gleicht der Aufruf die Lizenzuhr mit der Serverzeit ab.",
  }),
  "IDEM.key-reused": () => ({
    text: "Dieser Idempotency-Key wurde schon für eine andere Anfrage verwendet – ausgeführt wurde nichts.",
    hint: "Für jede neue Anfrage einen neuen Schlüssel verwenden; nur eine Wiederholung derselben Anfrage nutzt denselben.",
  }),

  // --- Benutzerverwaltung -------------------------------------------------
  "USERS.delete-self": () => ({
    text: "Den eigenen Login kann man nicht löschen – sonst wäre man ausgesperrt.",
    hint: "Von einem anderen Administrator-Login aus löschen.",
  }),
  "USERS.last-admin": (p) => ({
    text: `„${p.login}“ ist der letzte Login mit der Rolle Administrator und bleibt deshalb bestehen.`,
    hint: "Erst einen weiteren Administrator-Login anlegen.",
  }),
  "USERS.login-taken": (p) => ({
    text: `Den Login „${p.login}“ gibt es schon.`,
    hint: "Einen anderen Login-Namen w\u00E4hlen oder den vorhandenen Login in der Benutzerverwaltung zur\u00FCcksetzen.",
  }),
  // Reiner Client-Code: 413 auf der Anmelde- oder Passwortmaske. Der Rat von
  // ``REQ.too-large`` (Datei verkleinern) passt dort nicht.
  "AUTH.input-too-large": () => ({
    text: "Die Eingabe ist zu groß – der Server hat sie nicht angenommen.",
    hint: "Bitte die Felder leeren und neu ausfüllen; vermutlich ist etwas anderes hineingeraten.",
  }),
  // Reine Client-Codes: Auf die Anmeldung bzw. den Passwortwechsel kam bis zur
  // Frist keine Antwort (``sendCredentials``) bzw. auf den Wechsel keine klare
  // (``passwordChangeMayBeStored``). Ein Wechsel kann trotzdem gespeichert sein.
  "AUTH.login-no-answer": (p) => ({
    text: `Der Server hat nach ${p.seconds} Sekunden nicht geantwortet.`,
    hint: "Bitte erneut anmelden. Bleibt es dabei, die Betreuung des Servers informieren.",
  }),
  "AUTH.change-no-answer": (p) => ({
    text: `Der Server hat nach ${p.seconds} Sekunden nicht geantwortet – ob das Passwort schon geändert ist, steht nicht fest.`,
    hint: CHANGE_MAY_BE_STORED_HINT,
  }),
  "AUTH.change-outcome-open": () => ({
    text: "Vom Server kam keine klare Antwort – ob das Passwort schon geändert ist, steht nicht fest.",
    hint: CHANGE_MAY_BE_STORED_HINT,
  }),
  // Ein laengerer Login koennte sich nie anmelden (Obergrenze der Anmeldung).
  "USERS.login-too-long": (p) => ({
    text: `Der Login-Name ist zu lang${lengthLimitText(p.max)}.`,
    hint: "Bitte einen kürzeren Login-Namen angeben – ohne Angabe wird er aus dem Namen der Person gebildet.",
  }),
  // Das Profil neuer Login-Namen; bestehende behalten ihren Namen.
  "USERS.login-characters": (p) => ({
    text: { __proto__: null,
      space: "Der Login-Name darf nicht mit einem Leerzeichen beginnen oder enden.",
      control: "Der Login-Name enthält unsichtbare Zeichen oder Zeilenumbrüche.",
      slash: "Der Login-Name darf keinen Schrägstrich enthalten.",
      percent: "Der Login-Name darf kein Prozentzeichen vor zwei Ziffern oder den Buchstaben A bis F enthalten.",
      dots: "Der Login-Name darf nicht nur aus Punkten bestehen.",
    }[p.reason] || "Dieser Login-Name geht nicht.",
    hint: "Möglich sind Buchstaben, Ziffern, Punkte, Bindestriche und E-Mail-Adressen, z. B. „erika.musterfrau“.",
  }),
  "USERS.unknown-login": (p) => ({
    text: `Den Login „${p.login}“ gibt es nicht mehr.`,
    hint: "Vermutlich wurde er gerade gelöscht. Bitte die Seite neu laden.",
  }),
  "USERS.unknown-role": (p) => ({ text: `Diese Rolle gibt es nicht: ${p.roles}.` }),
  "USERS.no-role": () => ({
    text: "Ein Login braucht mindestens eine Rolle – ohne Rolle dürfte er nichts.",
  }),
  "USERS.unknown-agent": (p) => ({
    text: `Die Person „${p.agent}“ gibt es in keiner Organisation.`,
    hint: "Die Person zuerst in der Organisation anlegen, dann den Login dazu.",
  }),
  "USERS.agent-taken": (p) => ({
    text: `${p.agent} hat schon den Login „${p.login}“ – je Person gibt es genau einen Login.`,
    hint: "Den vorhandenen Login unter Administration → Benutzer zurücksetzen statt einen zweiten anzulegen.",
  }),
  // Passwortregeln: je Grund ein eigener Satz statt einer Sammelmeldung.
  "PW.too-short": (p) => ({ text: `Das neue Passwort ist zu kurz \u2013 mindestens ${p.min} Zeichen.` }),
  "PW.unchanged": () => ({ text: "Das neue Passwort muss sich vom bisherigen unterscheiden." }),
  // Erstpasswort noch nicht ersetzt: Der Kern sperrt alles ausser Anmeldedaten,
  // Passwortwechsel und Abmelden, bis ein eigenes Passwort vergeben ist.
  "PW.change-required": () => ({
    text: "Bitte zuerst ein eigenes Passwort vergeben – bis dahin ist das Konto gesperrt.",
    hint: "Neu anmelden; danach erscheint der Dialog zum Passwortwechsel.",
  }),

  // --- Vorbedingungen der Operationen (Regel OP) -------------------------
  "OP.model-too-large": (p) => ({
    text: `Das Modell würde zu groß: ${Number(p.count).toLocaleString("de-DE")} ${{ edges: "Pfeile", elements: "Datenelemente" }[p.kind] || "Schritte, Gateways und Ereignisse"}, möglich sind höchstens ${Number(p.limit).toLocaleString("de-DE")}.`,
    hint: p.kind === "elements"
      ? "Nicht mehr benötigte Datenelemente löschen oder einen Teil des Ablaufs als eigenen Prozess modellieren und als Teilprozess einfügen."
      : "Im Modell einen Teil des Ablaufs als eigenen Prozess modellieren und als Teilprozess einfügen. An einem einzelnen laufenden Vorgang geht das nicht – er kann nicht weiter wachsen.",
  }),
  "OP.not-found": (p) => ({
    text: `${OP_KIND_NAMES[p.kind] || "Das Element"} „${nm(p.name)}“ gibt es nicht (mehr).`,
    hint: "Ansicht neu laden – vermutlich wurde es inzwischen geändert oder entfernt.",
  }),
  "OP.already-exists": (p) => (p.kind === "data_access"
    ? {
        // Eine Bindung hat keine Kennung: Element und Schritt nennen sie.
        text: `${stepOf(p)} ist bereits genau so an „${p.name}“ gebunden.`,
        hint: "Die vorhandene Bindung bleibt; für die andere Richtung (lesen/schreiben) eine eigene Bindung anlegen.",
      }
    : {
        text: `${OP_KIND_NAMES[p.kind] || "Ein Element"} mit der Kennung „${p.name}“ gibt es schon.`,
        hint: "Eine andere Kennung wählen oder das vorhandene Element verwenden.",
      }),
  "OP.bad-id": (p) => ({
    text: `${OP_KIND_NAMES[p.kind] || "Das Element"} kann die Kennung „${p.id}“ nicht bekommen. ${idProblemText(p)}`,
    hint: "Eine andere Kennung wählen oder das Feld leer lassen – dann vergibt ProcWorks eine.",
  }),
  "OP.no-edge": (p) => ({
    text: `Zwischen „${p.source}“ und „${p.target}“ gibt es keine Verbindung, auf der sich einfügen ließe.`,
    hint: "Ansicht neu laden – vermutlich wurde das Modell inzwischen geändert.",
  }),
  "OP.after-end": () => ({ text: "Hinter dem Ende lässt sich nichts einfügen.", hint: "Am „+“ vor dem Ende einfügen." }),
  "OP.anchor-not-serial": () => ({
    text: "Hier lässt sich nicht einfügen – der Schritt hat mehrere Nachfolger.",
    hint: "Das „+“ auf der Verbindungslinie verwenden, an der eingefügt werden soll.",
  }),
  "OP.too-few-branches": () => ({ text: "Eine Verzweigung braucht mindestens zwei Zweige." }),
  "OP.discriminator-type": (p) => ({
    text: p.where === "LOOP"
      ? "Dieses Datenelement kann nicht über eine Wiederholung entscheiden."
      : "Nach diesem Datenelement kann nicht verzweigt werden.",
    hint: "Ein Element vom Typ Ja/Nein, Zahl oder Text wählen.",
  }),
  "OP.loop-discriminator-source": () => ({
    text: "Über die Wiederholung kann nur ein Datenelement des Vorgangs entscheiden, kein extern geliefertes.",
  }),
  "OP.loop-discriminator-type": () => ({
    text: "Für diese Wiederholungsbedingung muss das Merkmal Ja/Nein sein.",
    hint: "Ein Ja/Nein-Element wählen oder die Wiederhol-Werte angeben.",
  }),
  "OP.label-missing": () => ({ text: "Der neue Schritt braucht eine Bezeichnung." }),
  "OP.sync-self": () => ({ text: "Ein Schritt kann nicht auf sich selbst warten." }),
  "OP.sync-exists": () => ({ text: "Diese Warte-Beziehung gibt es schon." }),
  "OP.sync-missing": () => ({ text: "Diese Warte-Beziehung gibt es nicht." }),
  "OP.sync-sets-empty": () => ({ text: "Für einen Querschritt bitte Schritte davor und danach wählen." }),
  "OP.sync-not-parallel": () => ({
    text: "Warte-Beziehungen gibt es nur zwischen Schritten paralleler Zweige desselben Blocks.",
  }),
  "OP.move-self": () => ({ text: "Ein Schritt kann nicht hinter sich selbst verschoben werden." }),
  "OP.not-serial": () => ({
    text: "Dieser Schritt steht an einer Verzweigung und lässt sich so nicht verschieben oder entfernen.",
    hint: "Den ganzen Block über seine Verzweigung bearbeiten.",
  }),
  "OP.sole-loop-node": () => ({
    text: "Das ist der einzige Schritt der Schleife.",
    hint: "Erst einen weiteren Schritt in die Schleife einfügen oder die Schleife als Ganzes entfernen.",
  }),
  "OP.sole-parallel-node": () => ({
    text: "Das ist der einzige Schritt dieses parallelen Zweigs.",
    hint: "Erst einen weiteren Schritt einfügen oder den Zweig entfernen.",
  }),
  "OP.last-xor-branch": () => ({
    text: "Eine Entscheidung braucht mindestens einen Zweig mit Schritten.",
    hint: "Die ganze Verzweigung über die Entscheidung entfernen.",
  }),
  "OP.delete-start-end": () => ({ text: "Start und Ende lassen sich nicht entfernen." }),
  "OP.delete-split-instead": () => ({
    text: "Eine Zusammenführung wird nicht einzeln entfernt.",
    hint: "Die Verzweigung auswählen und entfernen – dann geht der ganze Block auf einmal.",
  }),
  "OP.delete-loop-instead": () => ({
    text: "Ein Schleifenende wird nicht einzeln entfernt.",
    hint: "Den Schleifenanfang auswählen und entfernen – dann geht die ganze Schleife auf einmal.",
  }),
  "OP.block-unclear": () => ({
    text: "Zu dieser Verzweigung lässt sich der Block nicht eindeutig bestimmen.",
    hint: "Das Modell ist nicht sauber blockstrukturiert – bitte melden, wenn es so entstanden ist.",
  }),
  "OP.no-empty-branch": () => ({ text: "Diese Entscheidung hat keinen leeren Zweig." }),
  "OP.no-data-access": () => ({ text: "Diese Datenbindung gibt es an diesem Schritt nicht." }),
  "OP.mask-empty": () => ({ text: "Eine Eingabemaske braucht mindestens ein Feld." }),
  "OP.mask-duplicate-field": () => ({
    text: "Ein Datenelement steht zweimal in der Maske.",
    hint: "Jedes Element nur einmal aufnehmen.",
  }),
  "OP.mask-columns": () => ({ text: "Eine Maske hat eine bis drei Spalten." }),
  "OP.no-mask": () => ({ text: "Dieser Schritt hat keine Eingabemaske." }),
  "OP.org-cycle": () => ({
    text: "So entstünde eine Schleife in der Abteilungsstruktur.",
    hint: "Eine Abteilung kann nicht unter sich selbst oder unter einer ihrer Unterabteilungen hängen.",
  }),
  "OP.shared-org": () => ({
    text: "Dieses Schema nutzt eine geteilte Organisation.",
    hint: "Rollen, Abteilungen und Personen dort pflegen – die Änderung gilt dann für alle verknüpften Schemata.",
  }),
  "OP.no-service": () => ({ text: "Dieser Schritt hat keinen Dienst." }),
  "OP.no-staff-rule": () => ({ text: "Dieser Schritt hat keine Bearbeiterzuordnung." }),
  "OP.no-subprocess": () => ({ text: "Dieser Schritt ist an keinen Teilprozess gebunden." }),
  "OP.automation-needs-service": () => ({
    text: "Für eine Automatik braucht der Schritt zuerst einen Dienst.",
    hint: "Unter „Dienst“ einen Dienst zuweisen, dann die Automatik einstellen.",
  }),
  "OP.wrong-node-kind": (p) => ({ text: OP_WRONG_KIND[p.what] || "Das geht an diesem Knoten nicht." }),
  "M5.adhoc": () => ({
    text: "Diese Instanz wurde einzeln angepasst (Ad-hoc-Änderung) und wird deshalb nicht automatisch migriert.",
    hint: "Sie läuft sicher auf ihrer Version weiter.",
  }),
  // --- Jeder Befund des Kerns traegt einen
  // Code. IDs in den Parametern loest ``nm()`` gegen das gezeigte Modell auf,
  // ``p.step`` ergaenzt ``findingText`` aus ``node_id``.
  "K2.degree": (p) => ({
    text: `${stepOf(p)} hat ${p.in} ${Number(p.in) === 1 ? "Eingang" : "Eingänge"} und ${p.out} ${Number(p.out) === 1 ? "Ausgang" : "Ausgänge"}; erwartet ist ${degreeText(p.expected)}.`,
    hint: "Typisch bei importiertem BPMN: Verbindungen fehlen oder ein Schritt hat mehrere Ein- oder Ausgänge.",
  }),
  "K4.unknown-node": () => ({ text: "Eine Warte-Beziehung verweist auf einen Schritt, den es nicht gibt." }),
  "K4.not-activity": () => ({ text: "Warte-Beziehungen verbinden nur Aufgaben-Schritte." }),
  "K4.not-parallel": () => ({
    text: "Eine Warte-Beziehung verbindet nur Schritte verschiedener Zweige derselben parallelen Verzweigung.",
  }),
  "K4.cycle": () => ({ text: "Die Warte-Beziehungen bilden mit dem Ablauf einen Kreis – die Schritte würden aufeinander warten." }),
  "K6.decision-not-loop-end": () => ({ text: "Eine Wiederholungsbedingung hängt an einem Knoten, der kein Schleifenende ist." }),
  "K6.unbalanced": (p) => ({ text: `Es gibt ${p.starts} Schleifenanfänge, aber ${p.ends} Schleifenenden.` }),
  "K6.start-unpaired": () => ({ text: "Zu einem Schleifenanfang gibt es kein passendes Schleifenende." }),
  "K6.end-unpaired": () => ({ text: "Zu einem Schleifenende gibt es keinen passenden Schleifenanfang." }),
  "K6.end-claimed-twice": () => ({ text: "Zwei Schleifenanfänge enden am selben Schleifenende – die Schleifen überkreuzen sich." }),
  "K6.empty-body": () => ({ text: "Die Schleife enthält keinen Schritt.", hint: "Einen Schritt in die Schleife legen oder sie entfernen." }),
  "K6.no-decision": () => ({ text: "Das Schleifenende hat keine Wiederholungsbedingung.", hint: "Am Schleifenende festlegen, wann wiederholt wird." }),
  "K6.discriminator-missing": (p) => ({ text: `Das Merkmal „${nm(p.element)}“ der Wiederholungsbedingung gibt es nicht.` }),
  "K6.discriminator-not-instance": (p) => ({ text: `Das Merkmal „${nm(p.element)}“ muss ein Vorgangsdatum sein, kein externes Datum.` }),
  "K6.discriminator-not-boolean": (p) => ({ text: `Das Merkmal „${nm(p.element)}“ muss Ja/Nein sein (ist ${typeName(p.type)}).` }),
  "K6.cells-need-boolean": () => ({ text: "Eine Wiederholungsbedingung ohne Wertbereiche braucht ein Ja/Nein-Merkmal." }),
  "K6.discriminator-type": (p) => ({
    text: `${merkmalOf(p)} vom Typ ${typeName(p.type)} kann über keine Wiederholung entscheiden.`,
    hint: "Erst die Wiederholungsbedingung auf ein anderes Merkmal umstellen.",
  }),
  "K6.kind-mismatch": (p) => ({
    text: `Die Wiederholungsbedingung passt nicht zum Typ ${typeName(p.type)} von ${merkmalOf(p, "ihrem Merkmal")}.`,
    hint: "Erst die Wiederholungsbedingung anpassen, dann den Typ ändern.",
  }),
  "K6.no-exit-cell": () => ({ text: "Die Wiederholungsbedingung hat keinen Wert, bei dem die Schleife endet – sie liefe endlos." }),
  "K6.no-repeat-cell": () => ({ text: "Die Wiederholungsbedingung hat keinen Wert, bei dem wiederholt wird." }),
  "K6.max-iterations": (p) => ({ text: `Die Höchstzahl der Durchläufe muss mindestens 2 sein (ist ${p.value}).` }),
  "K6.discriminator-not-written": (p) => ({
    text: `„${nm(p.element)}“ wird nicht in jedem Durchlauf der Schleife neu gesetzt – die Schleife entschiede auf altem Stand.`,
    hint: `In der Schleife einen Schritt „${nm(p.element)}“ schreiben lassen (Pflichtbindung).`,
  }),
  "K7.decision-not-split": () => ({ text: "Eine Verzweigungsbedingung hängt an einem Knoten, der keine Entscheidung ist." }),
  "K7.condition-not-on-split": () => ({ text: "Nur Verbindungen, die eine Entscheidung verlassen, können eine Bedingung tragen." }),
  "K7.no-decision": (p) => ({
    text: `${stepOf(p, "Die Entscheidung")} hat keine Bedingung, nach der ein Zweig gewählt wird.`,
    hint: "Ein Merkmal und die Wertbereiche der Zweige festlegen.",
  }),
  "K7.targets-mismatch": () => ({ text: "Die Zweige der Bedingung passen nicht zu den Ausgängen der Entscheidung." }),
  "K7.too-few-branches": () => ({ text: "Eine Entscheidung braucht mindestens zwei Zweige." }),
  "K7.two-empty-branches": () => ({ text: "Eine Entscheidung darf höchstens einen leeren Zweig haben." }),
  // Diese Befunde kommen meist aus einer abgelehnten Aenderung am Merkmal
  // (Loeschen, Typwechsel): Sie nennen deshalb Merkmal *und* Verzweigung und
  // sagen, was zuerst zu tun ist -- nicht den hypothetischen Folgezustand.
  "K7.discriminator-missing": (p) => ({
    text: `${merkmalOf(p, "Das Merkmal")} steuert ${branchOf(p)} – ohne dieses Merkmal kann dort nicht entschieden werden.`,
    hint: "Erst die Entscheidung auf ein anderes Merkmal umstellen oder die Verzweigung entfernen.",
  }),
  "K7.discriminator-not-instance": (p) => ({
    text: `${merkmalOf(p, "Das Merkmal")} steuert ${branchOf(p)} und muss deshalb ein Vorgangsdatum sein, kein externes Datum.`,
  }),
  "K7.discriminator-type": (p) => ({
    text: `${merkmalOf(p, "Das Merkmal")} steuert ${branchOf(p)}, kann das als ${typeName(p.type)} aber nicht.`,
    hint: "Erst die Entscheidung auf ein anderes Merkmal umstellen.",
  }),
  "K7.kind-mismatch": (p) => ({
    text: `${merkmalOf(p, "Das Merkmal")} steuert ${branchOf(p)}; deren Bedingung passt nicht zum Typ ${typeName(p.type)}.`,
    hint: "Erst die Bedingung der Entscheidung anpassen, dann den Typ ändern.",
  }),
  "K7.discriminator-unset": (p) => ({
    text: `Das Merkmal von ${stepOf(p, "der Entscheidung")} ist nicht auf jedem Weg gesetzt, wenn entschieden wird.`,
    hint: "Das Merkmal vorher in einem Schritt schreiben lassen (Pflichtbindung).",
  }),
  "K7.threshold-last-unbounded": () => ({ text: "Der letzte Wertbereich muss nach oben offen sein." }),
  "K7.threshold-only-last-unbounded": () => ({ text: "Nur der letzte Wertbereich darf nach oben offen sein." }),
  "K7.threshold-ascending": () => ({ text: "Die Grenzen der Wertbereiche müssen aufsteigen." }),
  "K7.threshold-not-finite": () => ({ text: "Die Grenzen der Wertbereiche müssen endliche Zahlen sein." }),
  "K7.boolean-two-branches": () => ({ text: "Eine Ja/Nein-Bedingung hat genau zwei Zweige." }),
  "K7.boolean-cover": () => ({ text: "Eine Ja/Nein-Bedingung braucht genau einen Ja- und einen Nein-Zweig." }),
  "K7.enum-one-otherwise": () => ({ text: "Eine Auswahl-Bedingung braucht genau einen Zweig „sonst“." }),
  "K7.otherwise-values": () => ({ text: "Der Zweig „sonst“ darf keine Werte aufzählen." }),
  "K7.enum-empty-branch": () => ({ text: "Jeder Zweig einer Auswahl-Bedingung braucht mindestens einen Wert." }),
  "K7.enum-duplicate": (p) => ({ text: `Der Wert ${p.value} steht in mehr als einem Zweig.` }),
  "D3.param-type": (p) => ({ text: `Der Parametertyp ${typeName(p.param_type)} passt nicht zu „${nm(p.element)}“ (${typeName(p.type)}).` }),
  "D4.unknown-node": () => ({ text: "Eine Datenbindung verweist auf einen Schritt, den es nicht gibt." }),
  "D4.not-activity": () => ({ text: "Daten lassen sich nur an Aufgaben-Schritte binden." }),
  "D4.unknown-element": (p) => ({ text: `Eine Datenbindung verweist auf das unbekannte Datenelement „${nm(p.element)}“.` }),
  "U1.unknown-node": () => ({ text: "Eine Eingabemaske hängt an einem Schritt, den es nicht gibt." }),
  "U1.not-activity": () => ({ text: "Eingabemasken gibt es nur an Aufgaben-Schritten." }),
  "U1.unknown-element": (p) => ({ text: `Ein Maskenfeld verweist auf das unbekannte Datenelement „${nm(p.element)}“.` }),
  "U2.duplicate-field": () => ({ text: "Zwei Felder der Maske haben dieselbe Kennung." }),
  "U2.element-twice": (p) => ({ text: `„${nm(p.element)}“ steht zweimal in derselben Maske.` }),
  "U2.empty-label": () => ({ text: "Ein Maskenfeld hat keine Beschriftung." }),
  "U2.widget-type": (p) => ({
    text: `In der Maske von ${stepOf(p, "einem Schritt")} kann das Bedienelement „${nm(p.element)}“ (${typeName(p.type)}) nicht darstellen.`,
    hint: "Das Feld in der Maske auf ein passendes Bedienelement umstellen oder entfernen.",
  }),
  "U2.dropdown-options": () => ({ text: "Eine Auswahlliste braucht mindestens zwei Einträge." }),
  "U2.duplicate-options": () => ({ text: "Eine Auswahlliste enthält einen Eintrag doppelt." }),
  "U2.options-not-dropdown": () => ({ text: "Nur eine Auswahlliste trägt Einträge." }),
  "U3.input-no-write": (p) => ({ text: `Das Eingabefeld für „${nm(p.element)}“ hat keine Schreibbindung am Schritt.` }),
  "U3.display-no-read": (p) => ({ text: `Das Anzeigefeld für „${nm(p.element)}“ hat keine Lesebindung am Schritt.` }),
  "C1.instance-with-binding": (p) => ({ text: `„${nm(p.element)}“ ist ein Vorgangsdatum und darf keine externe Anbindung tragen.` }),
  "C1.binding-kinds": (p) => ({ text: `„${nm(p.element)}“ braucht genau eine Art externer Anbindung.` }),
  "C1.binding-missing": (p) => ({ text: `Das externe Datenelement „${nm(p.element)}“ hat keine Anbindung.` }),
  "C1.unknown-connector": (p) => ({ text: `„${nm(p.element)}“ verweist auf den unbekannten Connector „${p.connector}“.` }),
  "C3.empty-entity": (p) => ({ text: `Für „${nm(p.element)}“ fehlt die Tabelle.` }),
  "C2.self-key": (p) => ({ text: `„${nm(p.element)}“ kann nicht sein eigener Schlüssel sein.` }),
  "C2.unknown-key": (p) => ({ text: `Der Schlüssel „${nm(p.key)}“ von „${nm(p.element)}“ existiert nicht.` }),
  "C2.key-not-instance": (p) => ({ text: `Der Schlüssel „${nm(p.key)}“ von „${nm(p.element)}“ muss ein Vorgangsdatum sein.` }),
  "C2.key-not-set": (p) => ({
    text: `Der Schlüssel „${nm(p.key)}“ für „${nm(p.element)}“ ist nicht auf jedem Weg gesetzt, bevor gelesen wird.`,
    hint: "Den Schlüssel vorher in einem Schritt schreiben lassen (Pflichtbindung).",
  }),
  "C4.type-mismatch": (p) => ({ text: `„${nm(p.element)}“ ist ${typeName(p.type)}, die Abfrage liefert aber ${typeName(p.result_type)}.` }),
  "C5.unknown-connector": (p) => ({ text: `„${nm(p.element)}“ verweist auf den unbekannten Connector „${p.connector}“.` }),
  "C5.empty-entity": (p) => ({ text: `Für die Abfrage von „${nm(p.element)}“ fehlt die Tabelle.` }),
  "C5.empty-column": (p) => ({ text: `Für die Abfrage von „${nm(p.element)}“ fehlt die Spalte.` }),
  "C5.operator-type": (p) => ({ text: `Der Vergleich ${p.operator} passt nicht zu einer Spalte vom Typ ${typeName(p.column_type)} (${nm(p.element)}).` }),
  "C5.unknown-source": (p) => ({ text: `Ein Filter von „${nm(p.element)}“ verweist auf das unbekannte Datenelement „${nm(p.source)}“.` }),
  "C5.source-not-instance": (p) => ({ text: `Der Filterwert „${nm(p.source)}“ für „${nm(p.element)}“ muss ein Vorgangsdatum sein.` }),
  "C5.source-type": (p) => ({ text: `Der Filterwert „${nm(p.source)}“ (${typeName(p.source_type)}) für „${nm(p.element)}“ passt nicht zur Spalte (${typeName(p.column_type)}).` }),
  "C5.source-unset": (p) => ({
    text: `Der Filterwert „${nm(p.source)}“ für „${nm(p.element)}“ ist nicht auf jedem Weg gesetzt, bevor gelesen wird.`,
    hint: "Den Filterwert vorher in einem Schritt schreiben lassen (Pflichtbindung).",
  }),
  "C6.no-unique-column": (p) => ({ text: `„${nm(p.element)}“ liest genau einen Datensatz, nennt aber keine eindeutige Spalte.` }),
  "C6.no-unique-filter": (p) => ({ text: `„${nm(p.element)}“ liest genau einen Datensatz, filtert aber nicht auf die eindeutige Spalte „${p.column}“.` }),
  "C6.aggregate-plain-column": (p) => ({ text: `„${nm(p.element)}“ fasst Datensätze zusammen, liest aber eine einfache Spalte.` }),
  "C6.empty-order": (p) => ({ text: `„${nm(p.element)}“ nimmt den ersten Datensatz, gibt aber keine Sortierung an.` }),
  "C7.type-mismatch": (p) => ({ text: `„${nm(p.element)}“ ist ${typeName(p.type)}, die Zielspalte aber ${typeName(p.column_type)}.` }),
  "C8.unknown-connector": (p) => ({ text: `Das Zurückschreiben von „${nm(p.element)}“ verweist auf den unbekannten Connector „${p.connector}“.` }),
  "C8.empty-entity": (p) => ({ text: `Für das Zurückschreiben von „${nm(p.element)}“ fehlt die Tabelle.` }),
  "C8.empty-column": (p) => ({ text: `Für das Zurückschreiben von „${nm(p.element)}“ fehlt die Zielspalte.` }),
  "C8.operator-type": (p) => ({ text: `Der Vergleich ${p.operator} passt nicht zu einer Spalte vom Typ ${typeName(p.column_type)} (${nm(p.element)}).` }),
  "C8.unknown-source": (p) => ({ text: `Ein Filter beim Zurückschreiben von „${nm(p.element)}“ verweist auf das unbekannte Datenelement „${nm(p.source)}“.` }),
  "C8.source-not-instance": (p) => ({ text: `Der Filterwert „${nm(p.source)}“ für „${nm(p.element)}“ muss ein Vorgangsdatum sein.` }),
  "C8.source-type": (p) => ({ text: `Der Filterwert „${nm(p.source)}“ (${typeName(p.source_type)}) für „${nm(p.element)}“ passt nicht zur Spalte (${typeName(p.column_type)}).` }),
  "C8.source-unset": (p) => ({
    text: `Der Filterwert „${nm(p.source)}“ ist nicht auf jedem Weg gesetzt, bevor „${nm(p.element)}“ zurückgeschrieben wird.`,
    hint: "Den Filterwert vorher in einem Schritt schreiben lassen (Pflichtbindung).",
  }),
  "C9.no-unique-column": (p) => ({ text: `Das Zurückschreiben von „${nm(p.element)}“ nennt keine eindeutige Spalte – es muss genau einen Datensatz treffen.` }),
  "C9.no-unique-filter": (p) => ({ text: `Das Zurückschreiben von „${nm(p.element)}“ filtert nicht auf die eindeutige Spalte „${p.column}“.` }),
  // C10: dieselbe Namenspruefung wie beim Zugriff selbst (DAL.*), aber im
  // Modell -- greift fuer jeden Eingang, auch den BPMN-Import.
  "C10.unsafe-name": (p) => ({
    text: `„${p.name}“ ist als Tabellen- oder Spaltenname für „${nm(p.element)}“ nicht zulässig.`,
    hint: "Erlaubt sind Buchstaben, Ziffern und Unterstrich; eine Tabelle darf ein Schema nennen (schema.tabelle).",
  }),
  "C10.system-entity": (p) => ({
    text: `„${p.name}“ ist eine Systemtabelle der Datenbank – „${nm(p.element)}“ kann sie nicht lesen oder schreiben.`,
    hint: "Eine fachliche Tabelle aus der Liste des Connectors wählen.",
  }),
  "Z1.unknown-role": (p) => ({ text: `Die Bearbeiterregel nennt die unbekannte Rolle „${nm(p.ref)}“.` }),
  "Z1.unknown-unit": (p) => ({ text: `Die Bearbeiterregel nennt die unbekannte Abteilung „${nm(p.ref)}“.` }),
  "Z1.unknown-agent": (p) => ({ text: `Die Bearbeiterregel nennt die unbekannte Person „${nm(p.ref)}“.` }),
  "Z1.unknown-node-ref": (p) => ({ text: `Die Bearbeiterregel verweist auf den unbekannten Schritt „${nm(p.ref)}“.` }),
  "Z1.unknown-node": () => ({ text: "Eine Bearbeiterregel hängt an einem Schritt, den es nicht gibt." }),
  "Z1.not-activity": () => ({ text: "Bearbeiter lassen sich nur Aufgaben-Schritten zuordnen." }),
  "Z1.no-operands-allowed": () => ({ text: "Diese Art von Bearbeiterregel darf keine Teilregeln enthalten." }),
  "Z1.reference-missing": () => ({ text: "Der Bearbeiterregel fehlt die Angabe, wer gemeint ist." }),
  "Z1.except-two": () => ({ text: "„außer“ braucht genau zwei Teilregeln: wer, und wer davon nicht." }),
  "Z1.too-few-operands": (p) => ({ text: `Diese Kombination braucht mindestens ${countLabel(Number(p.count), "Teilregel", "Teilregeln")}.` }),
  "Z1.agent-unknown-role": (p) => ({ text: `„${nm(p.agent)}“ hat die unbekannte Rolle „${nm(p.role)}“.` }),
  "Z1.agent-unknown-unit": (p) => ({ text: `„${nm(p.agent)}“ gehört zur unbekannten Abteilung „${nm(p.unit_ref)}“.` }),
  "Z1.own-deputy": (p) => ({ text: `„${nm(p.agent)}“ kann nicht die eigene Vertretung sein.` }),
  "Z1.unknown-deputy": (p) => ({ text: `Die Vertretung „${nm(p.deputy)}“ von „${nm(p.agent)}“ gibt es nicht.` }),
  "Z1.unknown-manager": (p) => ({ text: `Die Leitung „${nm(p.manager)}“ der Abteilung „${nm(p.unit)}“ gibt es nicht.` }),
  "Z1.unknown-parent": (p) => ({ text: `Die übergeordnete Abteilung „${nm(p.parent)}“ von „${nm(p.unit)}“ gibt es nicht.` }),
  "Z1.unit-cycle": () => ({ text: "Die Abteilungen sind im Kreis untergeordnet." }),
  "Z4.not-activity": () => ({ text: "Ein Dienst lässt sich nur an Aufgaben-Schritte binden." }),
  "A1.unknown-template": (p) => ({ text: `Die Dienst-Vorlage „${p.template}“ gibt es nicht.` }),
  "A2.executor-mismatch": (p) => ({ text: `„automatisch“ passt nicht zur Ausführungsart der Dienst-Vorlage „${p.template}“.` }),
  "A3.param-unbound": (p) => ({ text: `Der Pflichtparameter „${p.param}“ des Dienstes ist nicht belegt.` }),
  "A3.unknown-param": (p) => ({ text: `Die Dienst-Vorlage „${p.template}“ hat keinen Parameter „${p.param}“.` }),
  "A3.unknown-element": (p) => ({ text: `Der Parameter „${p.param}“ ist an das unbekannte Datenelement „${nm(p.element)}“ gebunden.` }),
  "A3.type-mismatch": (p) => ({ text: `Der Parameter „${p.param}“ (${typeName(p.param_type)}) passt nicht zu „${nm(p.element)}“ (${typeName(p.type)}).` }),
  "A3.input-unsupplied": (p) => ({
    text: `Der Dienst bekäme „${nm(p.element)}“ als Pflichtparameter „${p.param}“, bevor es auf jedem Weg im Vorgang gesetzt ist.`,
    hint: `Den Schritt hinter einen Schritt legen, der „${nm(p.element)}“ schreibt – oder den Parameter in der Dienst-Vorlage nicht als Pflicht führen. Schreibt ein externes System ein externes Datenelement, geht der Wert nur an die Datenquelle, nicht in den Vorgang.`,
  }),
  "I1.no-topic": () => ({ text: "Eine externe Aufgabe braucht ein Thema (Topic)." }),
  "I1.no-endpoint": () => ({ text: "Ein HTTP-Aufruf braucht einen Endpunkt." }),
  "I1.backoff-too-large": (p) => ({
    text: `${stepOf(p, "Ein automatischer Schritt")}: Die Wartezeit vor einem neuen Versuch darf höchstens einen Tag (${p.max} ms) betragen.`,
  }),
  "I1.timeout-too-large": (p) => ({
    text: `${stepOf(p, "Ein automatischer Schritt")}: Das Zeitlimit des HTTP-Aufrufs darf höchstens 30 Sekunden (${p.max} ms) betragen.`,
    hint: "Der Aufruf läuft während der Anfrage, die den Vorgang weiterschaltet – ein längeres Limit hielte diese Anfrage auf.",
  }),
  "I1.negative": (p) => ({
    text: `${stepOf(p, "Ein automatischer Schritt")}: ${({ retry_max: "Die Zahl der Wiederholungen", retry_backoff_ms: "Die Wartezeit vor einem neuen Versuch", request_timeout_ms: "Das Zeitlimit des HTTP-Aufrufs" })[p.setting] || "Ein Robustheitswert"} darf nicht negativ sein (${p.value}).`,
    hint: "0 bedeutet: keine Wiederholung, sofort bzw. das Standard-Zeitlimit.",
  }),
  "I1.retries-too-large": (p) => ({
    text: `${stepOf(p, "Ein automatischer Schritt")}: Es sind höchstens ${p.max} Wiederholungen erlaubt.`,
    hint: "Mit der wachsenden Wartezeit sind das schon Wochen; danach wird der Schritt als Störung gemeldet.",
  }),
  "I2.topic-with-endpoint": () => ({ text: "Eine externe Aufgabe darf keinen Endpunkt tragen." }),
  "I2.endpoint-with-topic": () => ({ text: "Ein HTTP-Aufruf darf kein Thema (Topic) tragen." }),
  "I2.automated-not-automatic": () => ({ text: "Eine angebundene Automatik muss als „automatisch“ markiert sein." }),
  "I3.unknown-element": (p) => ({ text: `Der Parameter „${p.param}“ verweist auf das unbekannte Datenelement „${nm(p.element)}“.` }),
  "I4.inline-reference": () => ({
    text: "Adressen und Zugangsdaten gehören nicht ins Modell, nur ein Verweis auf die Konfiguration.",
  }),
  "T1.negative-deadline": () => ({ text: "Der Termin des Prozesses darf nicht negativ sein." }),
  "T1.unknown-node": () => ({ text: "Eine Zeitvorgabe hängt an einem Schritt, den es nicht gibt." }),
  "T1.negative-duration": () => ({ text: "Die Höchstdauer darf nicht negativ sein." }),
  "T1.negative-lead": () => ({ text: "Die Soll-Zeit darf nicht negativ sein." }),
  "T1.deadline-not-finite": () => ({ text: "Der Termin des Prozesses muss eine endliche Zahl sein." }),
  "T1.duration-not-finite": () => ({ text: "Die Höchstdauer muss eine endliche Zahl sein." }),
  "T1.lead-not-finite": () => ({ text: "Die Soll-Zeit muss eine endliche Zahl sein." }),
  "T1.deadline-too-large": () => ({ text: "Der Termin des Prozesses darf höchstens 100 Jahre betragen." }),
  "T1.duration-too-large": () => ({ text: "Die Höchstdauer darf höchstens 100 Jahre betragen." }),
  "T1.lead-too-large": () => ({ text: "Die Soll-Zeit darf höchstens 100 Jahre betragen." }),
  "T3.not-activity": () => ({ text: "Eine Eskalation gibt es nur an Aufgaben-Schritten." }),
  "T3.automatic": () => ({ text: "Ein automatischer Schritt eskaliert nicht – dafür gibt es Störungen und Wiederholungen." }),
  "T3.no-target-time": () => ({ text: "Für eine Eskalation braucht der Schritt eine Soll-Zeit oder Höchstdauer." }),
  "T3.no-stages": () => ({ text: "Eine Eskalation braucht mindestens eine Stufe." }),
  "T3.negative-offset": () => ({ text: "Eine Eskalationsstufe darf nicht vor der Fälligkeit liegen." }),
  "T3.offsets-ascending": () => ({ text: "Die Eskalationsstufen müssen zeitlich aufeinander folgen." }),
  "T3.offset-not-finite": () => ({ text: "Der Zeitpunkt einer Eskalationsstufe muss eine endliche Zahl sein." }),
  "T3.offset-too-large": () => ({ text: "Eine Eskalationsstufe darf höchstens 100 Jahre nach der Fälligkeit liegen." }),
  "T3.node-ref-target": () => ({ text: "Eine Eskalation richtet sich an Rollen oder Abteilungen, nicht an den Bearbeiter eines Schritts." }),
  "T3.nobody": () => ({ text: "Das Ziel der Eskalation findet niemanden im Organisationsmodell." }),
  "N1.agent-mail": (p) => ({ text: `Die E-Mail-Adresse von „${nm(p.agent)}“ ist ungültig.` }),
  "N1.role-mail": (p) => ({ text: `Das Gruppenpostfach der Rolle „${nm(p.role)}“ ist ungültig.` }),
  "N1.unit-mail": (p) => ({ text: `Das Postfach der Abteilung „${nm(p.unit)}“ ist ungültig.` }),
  "N2.unknown-node": () => ({ text: "Eine E-Mail-Benachrichtigung hängt an einem Schritt, den es nicht gibt." }),
  "N2.not-activity": () => ({ text: "E-Mail-Benachrichtigungen gibt es nur an Aufgaben-Schritten." }),
  "N2.no-staff-rule": () => ({ text: "Ohne Bearbeiterzuordnung gibt es niemanden, der benachrichtigt werden kann." }),
  "N3.not-static": () => ({
    text: "Die Empfänger hängen vom Bearbeiter eines früheren Schritts ab – persönliche Mails lassen sich hier nicht modellieren.",
    hint: "Ein Gruppenpostfach verwenden.",
  }),
  "N3.no-address": (p) => ({ text: `„${nm(p.agent)}“ könnte zuständig sein, hat aber keine E-Mail-Adresse.` }),
  "N3.no-group": () => ({ text: "Die Bearbeiterregel nennt keine Rolle oder Abteilung – es gibt kein Gruppenpostfach." }),
  "N3.role-no-mailbox": (p) => ({ text: `Die Rolle „${nm(p.ref)}“ hat kein Gruppenpostfach.` }),
  "N3.unit-no-mailbox": (p) => ({ text: `Die Abteilung „${nm(p.ref)}“ hat kein Postfach.` }),
  "N3.performer-no-mailbox": () => ({ text: "Der Bearbeiter eines früheren Schritts hat kein Gruppenpostfach – dafür persönliche Mails verwenden." }),
  "N4.unknown-element": (p) => ({ text: `Der Platzhalter {${p.ref}} verweist auf ein unbekanntes Datenelement.` }),
  "N4.not-instance": (p) => ({ text: `Der Platzhalter {${p.ref}} ist kein Vorgangsdatum und steht im Mailtext nicht zur Verfügung.` }),
  "N4.not-set": (p) => ({ text: `Der Platzhalter {${p.ref}} ist nicht sicher gesetzt, wenn die Aufgabe bereit wird.` }),
  "H1.no-binding": () => ({ text: "Der Teilprozess-Schritt ist an keinen Teilprozess gebunden." }),
  "H1.not-subprocess": () => ({ text: "Eine Teilprozess-Bindung hängt an einem Schritt, der kein Teilprozess ist." }),
  "H1.target-missing": (p) => ({ text: `Den Teilprozess „${schemaName(p.target)}“ (Version ${p.version}) gibt es nicht.` }),
  "H1.target-not-released": (p) => ({ text: `Der Teilprozess „${schemaName(p.target)}“ ist nicht freigegeben.` }),
  "H2.unknown-parent-element": (p) => ({ text: `Die Übergabe verweist auf das unbekannte Datenelement „${nm(p.parent_element)}“.` }),
  "H2.unknown-target-element": (p) => ({ text: `Die Übergabe nennt das unbekannte Datenelement „${p.target_element}“ im Teilprozess.` }),
  "H2.type-mismatch": (p) => ({ text: `Die Übergabe verbindet „${nm(p.parent_element)}“ (${typeName(p.parent_type)}) mit „${p.target_element}“ (${typeName(p.target_type)}).` }),
  "H2.output-not-written": (p) => ({ text: `Der Teilprozess setzt „${p.target_element}“ nicht auf jedem Weg – „${nm(p.parent_element)}“ bliebe leer.` }),
  "H2.input-not-written": (p) => ({ text: `„${nm(p.parent_element)}“ ist nicht auf jedem Weg gesetzt, bevor der Teilprozess startet.` }),
  "H3.cycle": () => ({ text: "Die Teilprozesse enthalten sich gegenseitig – ein Prozess kann sich nicht selbst enthalten." }),
  "F1.no-released-version": () => ({ text: "Vom Folgeprozess gibt es keine passende freigegebene Version." }),
  "F1.not-released": () => ({ text: "Der Folgeprozess ist nicht freigegeben." }),
  "F2.unknown-source": (p) => ({ text: `Die Übergabe an den Folgeprozess verweist auf das unbekannte Datenelement „${nm(p.source_element)}“.` }),
  "F2.unknown-target": (p) => ({ text: `Die Übergabe nennt das unbekannte Datenelement „${p.target_element}“ im Folgeprozess.` }),
  "F2.type-mismatch": (p) => ({ text: `Die Übergabe verbindet „${nm(p.source_element)}“ (${typeName(p.source_type)}) mit „${p.target_element}“ (${typeName(p.target_type)}).` }),
  "F4.no-condition": () => ({ text: "Ein bedingter Folgeprozess hat keine Bedingung." }),
  // ``reason`` nennt der Kern sprachneutral. Laenge und Verschachtelung haben
  // einen eigenen Satz mit der Grenze; jeder andere Grund (und ein Befund ohne
  // ``reason``) behaelt den bisherigen Text mit der technischen Einzelheit.
  "F4.invalid-condition": (p) => {
    if (p.reason === "too-long") {
      return {
        text: `Die Bedingung des Folgeprozesses ist zu lang (mehr als ${p.limit} Zeichen).`,
        hint: "Bitte die Bedingung kürzer fassen – etwa über ein Datenelement, das ein Schritt davor setzt.",
      };
    }
    if (p.reason === "too-deep") {
      return {
        text: `Die Bedingung des Folgeprozesses ist zu tief verschachtelt (mehr als ${p.limit} Ebenen).`,
        hint: "Bitte die Bedingung vereinfachen – weniger Klammern und Rechenschritte ineinander.",
      };
    }
    return { text: `Die Bedingung des Folgeprozesses ist ungültig: ${p.error}` };
  },
  "F4.unknown-element": (p) => ({ text: `Die Bedingung des Folgeprozesses verweist auf das unbekannte Datenelement „${p.element}“.` }),
  "F4.condition-not-written": (p) => ({
    text: `Die Bedingung des Folgeprozesses liest „${nm(p.element)}“, das nicht auf jedem Weg gesetzt wird.`,
    hint: "Das Datenelement in einem Schritt auf jedem Weg schreiben lassen, z. B. über ein Ankreuzfeld.",
  }),
  // Folgeprozesse lassen sich in der Oberflaeche nicht bearbeiten -- der
  // Hinweis nennt deshalb nur den Weg, den es gibt (die Schnittstelle), samt
  // der Kennung der Verknuepfung und -- die Oberflaeche zeigt sie nirgends --
  // der des Modells (``followUpHint``). ``target``: Kennung des Zielmodells.
  "F4.condition-ignored": (p) => ({
    text: `Der Folgeprozess „${schemaName(p.target)}“ (Verknüpfung ${p.link}) startet bei jedem Abschluss – seine Bedingung wird nie ausgewertet.`,
    hint: followUpHint(p.link),
  }),
  "R1.not-found": () => ({ text: "Diesen Schritt gibt es in dem Vorgang nicht." }),
  "R1.after-end": () => ({ text: "Hinter dem Ende lässt sich nichts einfügen." }),
  "R1.anchor-not-serial": (p) => ({ text: `Hinter ${stepOf(p, "diesem Knoten")} lässt sich nichts einfügen – er hat mehr als einen Ausgang.` }),
  "R1.already-passed": (p) => ({ text: `Der Vorgang ist schon über ${stepOf(p, "diese Stelle")} hinaus – dort lässt sich nichts mehr ändern.` }),
  "R1.already-reached": (p) => ({ text: `${stepOf(p)} ist im Vorgang schon erreicht – ad hoc ändern lässt sich nur, was der Vorgang noch nicht erreicht hat.` }),
  "R1.delete-not-activity": () => ({ text: "Ad hoc lassen sich nur Aufgaben-Schritte entfernen." }),
  // Ad hoc darf die Vier-Augen-Regel eines laufenden Vorgangs nicht fallen.
  "R1.four-eyes": (p) => ({
    text: p.relation === "referenced"
      ? `${stepOf(p)} lässt sich ad hoc nicht entfernen: Für „${p.other_step || "einen späteren Schritt"}“ gilt das Vier-Augen-Prinzip mit Bezug auf diesen Schritt.`
      : `${stepOf(p)} lässt sich ad hoc nicht entfernen: Der Schritt sichert das Vier-Augen-Prinzip zu „${p.other_step || "einem früheren Schritt"}“.`,
    hint: "Das Vier-Augen-Prinzip gilt im laufenden Vorgang ohne Ausnahme. Soll die Regel entfallen, eine neue Revision des Prozesses anlegen und den Vorgang migrieren.",
  }),
  "R1.not-serial": () => ({ text: "Dieser Schritt liegt nicht auf einer einfachen Strecke und lässt sich ad hoc nicht entfernen." }),
  "R1.rename-not-step": () => ({ text: "Ad hoc lassen sich nur Schritte und Teilprozesse umbenennen." }),
  "OP.own-deputy": () => ({ text: "Eine Person kann nicht ihre eigene Vertretung sein." }),
  "OP.label-empty": (p) => ({ text: `${OP_KIND_NAMES[p.kind] || "Das Element"} braucht einen Namen.` }),
  "OP.label-too-long": (p) => ({ text: `Der Name ist zu lang – höchstens ${p.max} Zeichen.` }),
  "U6.label-too-long": (p) => ({ text: `${stepOf(p, "Eine Bezeichnung")} ist zu lang – höchstens ${p.max} Zeichen.` }),
  "U2.bounds-not-number": (p) => ({ text: `„${p.field}“: Unter- und Obergrenze gibt es nur bei Zahlenfeldern.` }),
  "U2.bounds-order": (p) => ({ text: `„${p.field}“: Die Untergrenze liegt über der Obergrenze.` }),
  "U2.bounds-not-finite": (p) => ({ text: `„${p.field}“: Unter- und Obergrenze müssen endliche Zahlen sein.` }),
  "U2.text-rule-not-text": (p) => ({ text: `„${p.field}“: Muster und Höchstlänge gibt es nur bei Textfeldern.` }),
  "U2.pattern-invalid": (p) => ({ text: `„${p.field}“: Das Muster ist kein gültiger regulärer Ausdruck.` }),
  "U2.pattern-too-long": (p) => ({ text: `„${p.field}“: Das Muster darf höchstens 200 Zeichen lang sein.` }),
  "U2.pattern-backreference": (p) => ({ text: `„${p.field}“: Das Muster darf nicht auf eine frühere Gruppe zurückverweisen (\\1, (?(1)…)).` }),
  "U2.pattern-too-complex": (p) => ({
    text: `„${p.field}“: Das Muster bietet zu viele Wege, dieselbe Eingabe zu erkennen – die Prüfung könnte bei langen Eingaben sehr lange dauern.`,
    hint: "Statt (a+)+ genügt a+; Alternativen sollten mit verschiedenen Zeichen beginnen, etwa (ab|cd) statt (a|ab); einzelne Zeichen lassen sich als Zeichenklasse schreiben: [ab]+.",
  }),
  "U2.length-invalid": (p) => ({ text: `„${p.field}“: Die Höchstlänge muss mindestens 1 sein.` }),
  "U4.below-min": (p) => ({ text: `„${p.field}“ muss mindestens ${p.min} sein.` }),
  "U4.above-max": (p) => ({ text: `„${p.field}“ darf höchstens ${p.max} sein.` }),
  "U4.too-long": (p) => ({ text: `„${p.field}“ darf höchstens ${p.max} Zeichen lang sein.` }),
  "U4.pattern": (p) => ({ text: `„${p.field}“ passt nicht zum vorgegebenen Format.` }),
  "U4.pattern-value-too-long": (p) => ({ text: `„${p.field}“ darf für die Formatprüfung höchstens ${p.max} Zeichen lang sein.` }),
  // Auswahlliste: ``options`` sind die waehlbaren Eintraege, kommagetrennt.
  "U4.not-an-option": (p) => ({
    text: `Der Wert für „${p.field}“ ist keiner der Einträge der Auswahlliste.`,
    hint: `Wählbar sind: ${p.options}. Bitte einen dieser Einträge auswählen – Groß- und Kleinschreibung und Leerzeichen zählen.`,
  }),
  "U5.too-many": (p) => ({ text: `Höchstens ${p.max} Datenelemente können einen Vorgang benennen.` }),
  "U5.unknown-element": (p) => ({ text: `Das Datenelement „${nm(p.element)}“ zur Benennung des Vorgangs gibt es nicht.` }),
  "U5.not-instance": (p) => ({ text: `„${p.element}“ ist ein externes Datum und kann den Vorgang nicht benennen.` }),
};

/**
 * Anzeigetext eines Befunds: aus dem Katalog, sonst die Kernmeldung.
 *
 * Im Rueckfall wird eine enthaltene Knoten-ID durch den Schrittnamen ersetzt,
 * soweit das geladene Schema ihn kennt -- so erscheint auch ein noch nicht
 * uebersetzter Befund nicht mit „act_246“.
 *
 * @param {{rule:string, message:string, node_id?:string|null, code?:string|null, params?:Object<string,string>}} f Befund
 * @param {{withHint?: boolean}} [opts] ``withHint`` haengt den Handlungsvorschlag an
 * @returns {string}
 */
/**
 * Anzeigename fuer eine ID aus Befund-Parametern.
 *
 * Viele Befunde des Kerns nennen IDs (Datenelement, Rolle, Person, Schritt),
 * weil der Kern an der Stelle nur die ID kennt. Aufgeloest wird gegen das
 * gezeigte Modell: Schritte (auch die des geoeffneten Vorgangs, der nach einem
 * anderen Modell oder einer Ad-hoc-Variante laufen kann),
 * Datenelemente, Rollen, Abteilungen, Personen. Unbenannte Knoten heissen
 * nach ihrem Zusammenhang (``nodeCaptionInContext``). Unbekanntes bleibt, wie es
 * ist -- ein Name aus dem Kern loest sich so auf sich selbst auf.
 * @param {string|undefined} id ID oder bereits ein Name
 * @returns {string}
 */
function nm(id) {
  if (id == null || id === "") return "\u2013";
  const models = [state.schema, instanceModel(state.instance)].filter(Boolean);
  for (const m of models) {
    const n = (m.nodes || idMap())[id];
    // Unbenannte Verzweigungen hiessen sonst alle „XOR ▶“ -- im Befund
    // unbrauchbar; mit Zusammenhang „Entscheidung nach „Betrag erfassen““.
    if (n) return nodeCaptionInContext(m, n);
    const d = (m.data_elements || idMap())[id];
    if (d) return d.name || id;
    const org = m.org_model || {};
    for (const map of [org.roles, org.org_units, org.agents]) {
      if (map && map[id]) return map[id].name || id;
    }
  }
  if (state.agentDirectory && state.agentDirectory[id]) return state.agentDirectory[id].name || id;
  return String(id);
}

/**
 * Fachliche Namen der Datentypen fuer **jede** Anzeige.
 * INTEGER/FLOAT/STRING/BOOLEAN/URI standen roh in Dialogen und Tabellen; die
 * API-Werte bleiben unveraendert (``value`` der Auswahllisten), nur die
 * Beschriftung ist deutsch.
 */
const DATA_TYPE_LABELS = {
  __proto__: null,
  INTEGER: "Ganzzahl", FLOAT: "Kommazahl", DECIMAL: "Betrag", STRING: "Text", DATE: "Datum", BOOLEAN: "Ja/Nein", URI: "Link",
};
function typeName(t) { return DATA_TYPE_LABELS[t] || t || "?"; }

/**
 * Titel eines Vorgangs aus seinen benennenden Werten (``display_fields``):
 * „Müller GmbH · Auftragswert: 8.880,00“ statt ``instance_14``. Texte stehen
 * pur; Zahlen und Ja/Nein tragen den Feldnamen davor, sonst sagt eine nackte
 * „8“ nichts. Formatiert wird nach Datentyp (``formatValue``): Betrag mit zwei
 * Stellen, Ganzzahl ohne Tausenderpunkt (Kennnummern). Leere Werte fallen
 * weg; ohne Werte ist der Titel leer und die Aufrufer fallen auf
 * ``instanceName`` (Startzeit) zurueck.
 * @param {{name: string, value: *, data_type?: string}[]|undefined} values
 *   ``context`` einer Aufgabe bzw. ein Eintrag aus ``GET /instance-titles``
 * @returns {string}
 */
function contextTitle(values) {
  return (values || [])
    .filter((v) => v.value !== null && v.value !== undefined && v.value !== "")
    .map((v) => {
      if (typeof v.value === "string") return v.value;
      const shown = formatValue({ data_type: v.data_type }, v.value);
      return v.name ? `${v.name}: ${shown}` : shown;
    })
    .join(" \u00B7 ");
}

/**
 * Text eines Modellhinweises (G-Gruppe) ohne interne Kennung.
 *
 * Der Kern formuliert Hinweise schon deutsch, nennt den Knoten darin aber per
 * Kennung („Das Gateway 'split_482' …“). Hier wird sie durch den lesbaren Namen
 * ersetzt -- bei unbenannten Verzweigungen „Entscheidung nach „Betrag
 * erfassen““ (``nodeCaptionInContext``). Hinweise sind beratend; die
 * Darstellung bleibt neutral (Klasse ``rule-hint``), nie rot wie ein Befund.
 *
 * @param {{code: string, message: string, node_id?: string|null}} h Hinweis
 * @param {object} schema Schema, auf das er sich bezieht
 * @returns {string}
 */
function hintText(h, schema) {
  const msg = (h && h.message) || "";
  const node = h && h.node_id && schema && (schema.nodes || idMap())[h.node_id];
  if (!node) return msg;
  return msg.split(`'${h.node_id}'`).join(`\u201E${nodeCaptionInContext(schema, node)}\u201C`);
}

/**
 * Lesbarer Name eines Vorgangs -- nie die interne Kennung allein.
 *
 * Reihenfolge: die benennenden Werte (``display_fields``, z. B. „Müller GmbH
 * · A-4711“); fehlen sie (noch -- beim ersten Schritt sind sie meist leer),
 * „Vorgang vom 01.10., 14:03“ aus der Startzeit; ohne Startzeit (Altbestand)
 * schlicht „Vorgang“. Die Kennung zeigt ``instanceNameCell`` klein darunter.
 *
 * @param {string|null|undefined} startedAt ISO-Zeitpunkt des Starts
 * @param {{name: string, value: *}[]|undefined} values benennende Werte
 * @returns {string}
 */
function instanceName(startedAt, values) {
  const title = contextTitle(values);
  if (title) return title;
  const d = startedAt ? new Date(startedAt) : null;
  if (d && !isNaN(d.getTime())) {
    const when = d.toLocaleString("de-DE",
      { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    return `Vorgang vom ${when}`;
  }
  return "Vorgang";
}

/**
 * Tabellenzelle bzw. Kopfzeile fuer einen Vorgang: Name gross, Kennung klein
 * darunter (fuer Rueckfragen und den Bezug zum Audit-Log), Kennung auch im
 * Tooltip.
 * @param {string} id Kennung des Vorgangs
 * @param {string|null|undefined} startedAt Startzeit (ISO)
 * @param {{name: string, value: *}[]|undefined} values benennende Werte
 * @returns {HTMLElement}
 */
function instanceNameCell(id, startedAt, values) {
  return el("div", { title: `Kennung: ${id}` }, instanceName(startedAt, values),
    el("div", { class: "task-context" }, id));
}

/**
 * Benennende Werte eines geladenen Vorgangs gemaess seinem Schema.
 * @param {object} inst Vorgang (mit ``data_values``)
 * @param {object} schema Schema, gegen das er laeuft
 * @returns {{name: string, value: *}[]}
 */
function instanceValues(inst, schema) {
  const elems = (schema && schema.data_elements) || {};
  return ((schema && schema.display_fields) || []).map((eid) => ({
    name: (elems[eid] && elems[eid].name) || eid, value: (inst.data_values || idMap())[eid],
    data_type: elems[eid] && elems[eid].data_type,
  }));
}

/**
 * Anzeigename eines Vorgangs in seiner Detailansicht (ohne Kennung -- die
 * steht im Tooltip der Aufrufer).
 * @param {object} inst Vorgang
 * @param {object} schema Schema, gegen das er laeuft
 * @returns {string}
 */
function instanceCaption(inst, schema) {
  return instanceName(inst.started_at, instanceValues(inst, schema));
}

/** Name eines Schemas (Teilprozess, Folgeprozess) aus seiner ID, ohne Version. */
function schemaName(id) { return (state.schemaNames && state.schemaNames[id]) || id; }

/**
 * Hinweis zum Befund „Bedingung eines Folgeprozesses wird nie ausgewertet“:
 * wie die Verknuepfung ueber die Schnittstelle entfernt und neu angelegt wird.
 *
 * Der Befund traegt nur die Kennungen von Verknuepfung und Zielmodell; die
 * Kennung des eigenen Modells kommt aus dem gezeigten Modell (``state.schema``),
 * **nur** wenn es die Verknuepfung wirklich besitzt -- sonst steht dort „…“
 * statt einer falschen Kennung oder eines Platzhalters wie ``{id}``. Die
 * Kennung des Befunds selbst bleibt dabei unveraendert (der Kern gibt das
 * Modell bewusst nicht mit: eine Revision bekommt eine neue Kennung, der
 * Befund galte sonst als neu und sperrte sie).
 *
 * Eine Bedingung liest Datenelemente ueber ihre Kennung (``data_… > 5``), nicht
 * ueber ihren Namen -- eine alte, nie gepruefte Bedingung mit ``betrag > 5``
 * liesse sich so nicht neu anlegen. Der Hinweis sagt das und nennt fuer jedes
 * Datenelement, dessen *Namen* die alte Bedingung als Wort benutzt, die
 * Kennung (``„betrag“ als data_704148``); Woerter, die schon Kennungen sind,
 * bleiben aussen vor.
 *
 * @param {string} linkId Kennung der Verknuepfung (``params.link``)
 * @returns {string} der Hinweissatz; nie mit ``{id}``
 */
function followUpHint(linkId) {
  const schema = state.schema;
  const link = schema && (schema.follow_up_links || []).find((l) => l && l.id === linkId);
  const base = link ? `/schemas/${schema.id}` : "…";
  let ids = "";
  if (link && link.condition) {
    const elements = Object.entries(schema.data_elements || {});
    const words = new Set(String(link.condition).match(/[\p{L}\p{N}_]+/gu) || []);
    const named = elements
      .filter(([id, d]) => d && d.name && d.name !== id && words.has(d.name) && !words.has(id))
      .map(([id, d]) => `„${d.name}“ als ${id}`);
    if (named.length) ids = `: ${named.join(", ")}`;
  }
  return `Ändern lässt sich das nur über die Schnittstelle: die Verknüpfung mit DELETE ${base}/follow-up/${linkId} entfernen und – soll die Bedingung gelten – mit dem Auslöser „bedingt“ (CONDITIONAL) neu anlegen, sonst ohne Bedingung. In der Bedingung stehen Datenelemente mit ihrer Kennung, nicht mit ihrem Namen (z. B. data_… > 5)${ids}.`;
}

/**
 * Der Schritt eines Befunds als Satzanfang: „„Pruefen““ oder ein Ersatzwort.
 * @param {object} p Parameter (``step`` ergaenzt ``findingText`` aus ``node_id``)
 * @param {string} [fallback] Ersatz, wenn der Befund keinen Schritt nennt
 */
/**
 * Deutscher Name eines BPMN-Elements, das der Import ablehnt.
 * @param {string} element lokaler Elementname, z. B. "inclusiveGateway"
 * @returns {string} Name mit dem BPMN-Begriff in Klammern
 */
function bpmnElementName(element) {
  const names = {
    __proto__: null,
    inclusiveGateway: "ODER-Gateway (inclusiveGateway)",
    eventBasedGateway: "ereignisbasiertes Gateway (eventBasedGateway)",
    complexGateway: "komplexes Gateway (complexGateway)",
    intermediateCatchEvent: "Zwischenereignis (intermediateCatchEvent)",
    intermediateThrowEvent: "ausl\u00F6sendes Zwischenereignis (intermediateThrowEvent)",
    boundaryEvent: "angeheftetes Ereignis (boundaryEvent)",
    callActivity: "Aufruf eines anderen Prozesses (callActivity)",
    subProcess: "eingebetteter Teilprozess (subProcess)",
    transaction: "Transaktion (transaction)",
    adHocSubProcess: "Ad-hoc-Teilprozess (adHocSubProcess)",
    standardLoopCharacteristics: "Wiederholung des Schritts (standardLoopCharacteristics)",
    multiInstanceLoopCharacteristics: "Mehrfachausführung des Schritts (multiInstanceLoopCharacteristics)",
    isForCompensation: "Ausführung nur zum Rückgängigmachen (isForCompensation)",
    startQuantity: "Start erst nach mehreren Eingängen (startQuantity)",
    completionQuantity: "mehrfaches Weiterlaufen nach dem Schritt (completionQuantity)",
    instantiate: "Start eines Vorgangs durch eine Nachricht (instantiate)",
    default: "Standardweg (default), der nicht zu den übrigen Wegen passt",
    conditionExpression: "Bedingung, die leer ist oder nicht als Text am Pfeil steht (conditionExpression)",
    timerEventDefinition: "Zeitereignis (timerEventDefinition)",
    messageEventDefinition: "Nachrichtenereignis (messageEventDefinition)",
    signalEventDefinition: "Signalereignis (signalEventDefinition)",
    conditionalEventDefinition: "Bedingungsereignis (conditionalEventDefinition)",
    terminateEventDefinition: "sofortiger Abbruch des ganzen Vorgangs (terminateEventDefinition)",
    errorEventDefinition: "Fehlerereignis (errorEventDefinition)",
    escalationEventDefinition: "Eskalationsereignis (escalationEventDefinition)",
    compensateEventDefinition: "Kompensationsereignis (compensateEventDefinition)",
    cancelEventDefinition: "Abbruch einer Transaktion (cancelEventDefinition)",
    linkEventDefinition: "Sprungereignis (linkEventDefinition)",
    eventDefinitionRef: "Verweis auf eine Ereignisart (eventDefinitionRef)",
  };
  return names[element] || element || "?";
}

/** Elemente, in denen eine Datei einen Teilprozess zeichnet; der Import nimmt keins davon an. */
const BPMN_SUBPROCESS_TAGS = new Set(["callActivity", "subProcess", "transaction", "adHocSubProcess"]);

/**
 * Wie sich eine abgelehnte Angabe zum Ablauf so zeichnen laesst, dass der
 * Import das Gemeinte ergibt.
 *
 * Die Angabe nur zu entfernen genuegt meist nicht: Der Import naehme die Datei
 * dann an, der Ablauf waere aber ein anderer (ohne Standardweg laufen von einem
 * Schritt alle Wege zugleich). Wo Entfernen richtig ist, sagt der Rat, was an
 * die Stelle der Angabe tritt. Ob ein Ereignis am Start oder am Ende steht,
 * nennt der Kern nicht -- wo beides vorkommt, gilt der Rat fuer beide.
 * @param {string} element lokaler Name des Elements oder Attributs
 * @returns {string} ganze Saetze; fuer Unbekanntes ein allgemeiner Rat
 */
function bpmnDetailAdvice(element) {
  const start = "Einen Vorgang startet in ProcWorks eine Person oder ein anderes System über die Schnittstelle, auch zu einem festen Zeitpunkt.";
  const end = "Was am Ende geschehen soll, als eigenen Schritt vor dem Ende zeichnen.";
  const choice = "Die Verzweigung als exklusives Gateway (XOR) zeichnen und an jeden Pfeil dahinter eine Bedingung als Text schreiben, zum Beispiel „Betrag < 1000“ und „Betrag >= 1000“. Die Angabe nur zu entfernen genügt nicht: Ohne Gateway laufen alle Wege zugleich.";
  const remove = "Bitte die Angabe im Modellierwerkzeug entfernen.";
  const advice = {
    __proto__: null,
    standardLoopCharacteristics: `${remove} Den Schritt nach dem Import in ProcWorks durch eine Schleife ersetzen, sonst läuft er nur einmal.`,
    multiInstanceLoopCharacteristics: "Steht die Anzahl fest, je Ausführung einen eigenen Zweig mit diesem Schritt hinter einem parallelen Gateway (UND) zeichnen. Sonst die Angabe entfernen und den Schritt nach dem Import in ProcWorks durch eine Schleife ersetzen; die Durchläufe folgen dann nacheinander.",
    isForCompensation: "Das Rückgängigmachen als gewöhnlichen Schritt in einen eigenen Zweig hinter ein exklusives Gateway (XOR) zeichnen, mit einer Bedingung an jedem Pfeil.",
    startQuantity: "Soll der Schritt auf mehrere Wege warten, diese davor mit einem parallelen Gateway (UND) zusammenführen und die Angabe entfernen.",
    completionQuantity: "Sollen nach dem Schritt mehrere Wege zugleich laufen, sie dahinter mit einem parallelen Gateway (UND) öffnen und die Angabe entfernen.",
    instantiate: `${start} ${remove} Wartet der Schritt nur auf die Nachricht, entfällt auch er.`,
    default: `${choice} Steht dort schon ein Gateway mit einem Zweig für alle übrigen Werte, gehört der Standardweg an diesen Zweig.`,
    conditionExpression: choice,
    timerEventDefinition: `${start} ${remove}`,
    conditionalEventDefinition: `${start} ${remove}`,
    messageEventDefinition: `${start} ${end} ${remove}`,
    signalEventDefinition: `${start} ${end} ${remove}`,
    terminateEventDefinition: `In ProcWorks endet ein Vorgang erst, wenn alle parallelen Wege fertig sind; keiner wird abgebrochen. ${remove} Laufen an dieser Stelle keine Wege nebeneinander, ändert das nichts – sonst bitte prüfen, ob der Ablauf so noch stimmt.`,
    errorEventDefinition: `${end} ${remove}`,
    escalationEventDefinition: `${end} ${remove}`,
    compensateEventDefinition: `${end} ${remove}`,
    cancelEventDefinition: `${end} ${remove}`,
    linkEventDefinition: "Den Sprung durch einen Pfeil zwischen den beiden Stellen ersetzen.",
    eventDefinitionRef: `${start} ${end} ${remove}`,
  };
  return advice[element]
    || `${remove} Was sie bewirkt, nach dem Import in ProcWorks nachbilden – sonst läuft der Vorgang anders als gezeichnet.`;
}

// Wertebereich einer Luecke/Ueberlappung aus ``from``/``to`` ("" = offen).
function thresholdRange(p) {
  if (p.from && p.to) return `ab ${p.from} und unter ${p.to}`;
  if (p.from) return `ab ${p.from}`;
  return `unter ${p.to}`;
}
function stepOf(p, fallback) { return p.step ? `„${p.step}“` : (fallback || "Dieser Schritt"); }

/**
 * Das Merkmal eines Entscheidungs- oder Schleifenbefunds als Satzteil.
 *
 * Der Kern liefert die Element-ID in ``p.element``; ``nm`` loest sie gegen das
 * gezeigte Modell auf. Nach einer abgelehnten Loeschung steht das Element dort
 * noch -- so erscheint der Name, nicht der hypothetische Folgezustand.
 * @param {object} p Befund-Parameter
 * @param {string} [fallback] Satzteil, wenn der Kern kein Element nennt
 *   (aeltere Befunde); Standard „Das Merkmal“
 * @returns {string} z. B. „Betrag“ in deutschen Anfuehrungszeichen
 */
function merkmalOf(p, fallback) { return p.element ? `„${nm(p.element)}“` : (fallback || "Das Merkmal"); }

/**
 * Die betroffene Verzweigung eines K7-Befunds als Satzteil.
 *
 * Benannt: „die Verzweigung „Betrag hoch?““. Unbenannt traegt ``p.step`` schon
 * den Zusammenhang („Entscheidung nach „Betrag erfassen““, siehe ``nm``) und
 * wird nur mit Artikel versehen -- sonst stuende das Wort doppelt und die
 * Anfuehrungszeichen geschachtelt. ``p.step``/``p._nodeId`` ergaenzt
 * ``findingText`` aus ``node_id``.
 * @param {object} p Befund-Parameter
 * @returns {string} Satzteil ohne Satzzeichen; ohne Schritt „eine Verzweigung“
 */
function branchOf(p) {
  if (!p.step) return "eine Verzweigung";
  const node = p._nodeId && state.schema && (state.schema.nodes || idMap())[p._nodeId];
  if (node && !(node.label || "").trim()) return `die ${p.step}`;
  return `die Verzweigung „${p.step}“`;
}

/**
 * Eine Größe in Bytes als „2 MiB“ bzw. „1,5 MiB“ (höchstens eine
 * Nachkommastelle, deutsches Dezimalkomma) -- dieselbe Einheit, in der der
 * Betrieb die Grenze einstellt und der mitgelieferte Webserver sie nennt.
 *
 * @param {number} bytes Größe in Bytes, wie der Kern sie meldet.
 * @returns {string} Der Wert mit Einheit; unter 0,1 MiB „weniger als 0,1 MiB“.
 */
function mebibytesLabel(bytes) {
  const mib = Number(bytes) / (1024 * 1024);
  if (mib < 0.1) return "weniger als 0,1 MiB";
  return `${mib.toLocaleString("de-DE", { maximumFractionDigits: 1 })} MiB`;
}

/**
 * Die Obergrenze einer Eingabe als Satzteil „ (höchstens 1.024 Zeichen)“ für
 * die Meldungen zu langen Login-Namen und Passwörtern.
 *
 * @param {number|string} max Höchstzahl der Zeichen, wie der Kern sie meldet
 *   (Zahl oder Ziffernfolge).
 * @returns {string} Der Satzteil mit führendem Leerzeichen; leer, wenn der
 *   Kern keine (lesbare) Grenze mitgibt -- der Satz steht dann ohne sie.
 */
function lengthLimitText(max) {
  const n = Number(max);
  if (max === undefined || max === null || max === "" || !Number.isFinite(n)) return "";
  return ` (höchstens ${n.toLocaleString("de-DE")} Zeichen)`;
}

/**
 * Eine Wartezeit als Satzteil: „in 30 Sekunden“, „in 1 Sekunde“, ab zwei
 * Minuten „in 3 Minuten“ (aufgerundet -- nie kuerzer als die wirkliche
 * Wartezeit).
 *
 * @param {number|string} seconds Verbleibende Sekunden, wie der Kern sie
 *   meldet (Zahl oder Ziffernfolge).
 * @returns {string} Der Satzteil; „später“, wenn keine (lesbare, positive)
 *   Zahl mitkommt -- der Satz steht dann ohne Zeitangabe.
 */
function waitText(seconds) {
  const n = Math.ceil(Number(seconds));
  if (seconds === undefined || seconds === null || seconds === "" || !Number.isFinite(n) || n <= 0) {
    return "später";
  }
  if (n < 120) return n === 1 ? "in 1 Sekunde" : `in ${n} Sekunden`;
  return `in ${Math.ceil(n / 60)} Minuten`;
}

/** „in=1, out>=2“ aus K2 als Satzteil. */
function degreeText(expected) {
  const m = /in(>=|=)(\d+), out(>=|=)(\d+)/.exec(expected || "");
  if (!m) return expected || "?";
  const q = (op, n, one, many) => `${op === ">=" ? "mindestens " : "genau "}${countLabel(Number(n), one, many)}`;
  return `${q(m[1], m[2], "Eingang", "Eingänge")} und ${q(m[3], m[4], "Ausgang", "Ausgänge")}`;
}

function findingText(f, opts) {
  const entry = f && f.code && FINDING_TEXTS[f.code];
  if (entry) {
    // ``step`` ergaenzen, wo der Kern nur ``node_id`` mitgibt.
    const params = Object.assign({}, f.params || {});
    if (!params.step && f.node_id) params.step = nm(f.node_id);
    // Fuer Satzteile, die die Knotenart brauchen (``branchOf``).
    if (f.node_id) params._nodeId = f.node_id;
    const t = entry(params);
    return opts && opts.withHint && t.hint ? `${t.text} ${t.hint}` : t.text;
  }
  let msg = (f && f.message) || "";
  const nodes = state.schema && state.schema.nodes;
  if (nodes) {
    msg = msg.replace(/'([A-Za-z0-9_-]+)'/g, (m, id) =>
      nodes[id] && nodes[id].label ? `„${nodes[id].label}“` : m);
  }
  return msg;
}

/** Befundzeile fuer Listen und Meldungen: „Regel – Text“ (Regel bleibt als Kuerzel stehen). */
function findingLine(f, opts) {
  return `${f.rule}: ${findingText(f, opts)}`;
}

function describeError(err) {
  // err.detail can be: string, {message}, {findings:[{rule,message,node_id,code,params}]}
  const d = err && err.detail;
  if (!d) return { title: err.message || "Fehler", lines: [] };
  // 403 der Rollenpruefung kommt als nacktes „forbidden“.
  if (err.status === 403 && d === "forbidden") {
    return { title: "Daf\u00FCr fehlt dir die Berechtigung.", lines: ["Wende dich an deine Administration, wenn du diese Aktion brauchst."] };
  }
  if (typeof d === "string") return { title: d, lines: [] };
  if (d.findings) {
    // Gleich lautende Zeilen nur einmal: Mehrere Befunde koennen fachlich
    // identisch formuliert sein (gleiche Regel, gleicher Bezug).
    const lines = [...new Set(d.findings.map((f) => findingLine(f, { withHint: true })))];
    // Titel ohne Fachjargon; die Regel steht als Kuerzel vor jeder Zeile.
    // „mehrere Gruende“ zaehlt, was zu lesen ist, nicht die Befunde dahinter.
    return {
      title: lines.length > 1 ? "Diese Änderung ist nicht zulässig – mehrere Gründe" : "Diese Änderung ist nicht zulässig",
      lines,
    };
  }
  // Ein Boundary-Befund mit Code (z. B. die SSRF-Pruefung der Webhooks) wird im
  // selben Katalog formuliert wie ein Regelbefund -- sonst stuende hier wieder
  // ein englischer Satz.
  if (d.code) return { title: findingText(d, { withHint: true }), lines: [] };
  // Eine Zahl ausserhalb des erlaubten Bereichs meldet die Eingabepruefung des
  // Kerns als Liste; ``ctx`` traegt die Grenze.
  const range = Array.isArray(d) && d.find((e) => e && e.ctx && ("le" in e.ctx || "ge" in e.ctx));
  if (range) {
    return {
      title: findingText({ code: "REQ.out-of-range", params: { ...range.ctx, value: range.input } }, { withHint: true }),
      lines: [],
    };
  }
  if (d.message) return { title: d.message, lines: [] };
  return { title: "Fehler", lines: [] };
}

/**
 * Zeigt einen gescheiterten API-Aufruf als Fehlermeldung an.
 *
 * Buendelt das Muster ``describeError`` + ``toast("err", …)``, das fast jede
 * Aktion in ihrem ``catch`` braucht. Formuliert wird ausschliesslich in
 * ``describeError`` (Regelbefunde ueber ``findingText``, 403 als Satz); diese
 * Funktion reicht Titel und Zeilen nur unveraendert an ``toast`` weiter.
 * Ausnahme: Ein Fehler mit ``noticeShown`` (abgelaufene Sitzung, die
 * Anmeldemaske nennt den Grund schon, siehe ``request``) zeigt nichts.
 *
 * @param {*} err Der gefangene Fehler (typisch ``{status, detail}`` aus
 *   ``request``, aber auch ein gewoehnlicher ``Error``).
 * @returns {void}
 */
function toastError(err) {
  // Abgelaufene Sitzung: Die Anmeldemaske nennt den Grund bereits
  // (``expireSession``); eine Meldung daneben wiederholte ihn nur.
  if (err && err.noticeShown) return;
  const d = describeError(err);
  toast("err", d.title, d.lines);
}

