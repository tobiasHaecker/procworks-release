// SPDX-License-Identifier: BUSL-1.1
"use strict";

/* ProcWorks Web-Client - API-Zugriff und Modal.
 *
 * Der einzige Weg zur API (``request``) und der gemeinsame Dialog
 * (``openModal``).
 *
 * Klassisches Skript ohne Build: index.html laedt es in fester Reihenfolge
 * vor app.js, alle Skripte teilen sich den globalen Gueltigkeitsbereich.
 * Beim Laden ausgefuehrter Code darf nur Deklarationen aus diesem oder
 * einem frueher geladenen Skript verwenden.
 */

// --------------------------------------------------------------------------
// Web-Client
// --------------------------------------------------------------------------

/**
 * Der einzige Weg, auf dem dieser Client die API erreicht.
 *
 * Genau deshalb sitzt hier der Sperrpunkt der gefuehrten Tour: Solange eine
 * Sandkasten-Tour laeuft, beantwortet ``Tour.intercept`` jeden schreibenden
 * Aufruf aus einer Aufzeichnung, und es findet KEIN fetch statt. Dadurch
 * entstehen durch Tutorial-Eingaben keine dauerhaften Daten.
 * Ausserhalb der Tour ist der Aufruf ein No-op.
 *
 * @param {string} method HTTP-Methode.
 * @param {string} path Pfad ab der API-Basis.
 * Ein **Serverausfall** (kein fetch moeglich, oder 502/503/504 ohne
 * JSON-Rumpf des Kerns -- so antwortet der vorgeschaltete Proxy, wenn die
 * API steht) setzt die Statusanzeige auf „getrennt“ und wirft
 * ``{status, unreachable: true, detail: {code: "NET.unreachable"}}``
 * (``unreachableError``). Jede Antwort des Kerns -- auch ein 502 mit
 * JSON-Rumpf, wenn ein angebundenes Fremdsystem scheitert, oder eine
 * 4xx-Ablehnung -- gilt als „verbunden“.
 *
 * Eine **413, die kein JSON ist** (ein fremder Proxy lehnt eine zu grosse
 * Anfrage mit einer HTML- oder Textseite ab), wird mit dem Katalogcode
 * ``REQ.too-large`` geworfen -- nicht als „hier antwortet kein
 * ProcWorks-Server“. Eine 413 mit JSON-``detail`` (Kern oder mitgelieferter
 * Webserver) und eine ganz ohne Rumpf bleiben unveraendert.
 *
 * @param {string} method HTTP-Methode.
 * @param {string} path Pfad ab der API-Basis.
 * @param {object} [body] Anfragekoerper (JSON).
 * @param {AbortSignal} [signal] bricht die Anfrage ab (nur ``sendCredentials``);
 *   ohne ihn wartet sie wie jede andere so lange wie der Browser.
 * @returns {Promise<*>} Antwortkoerper; wirft bei Fehlern {status, detail}
 *   (bei einem Ausfall zusaetzlich ``unreachable: true``; antwortet unter der
 *   Adresse etwas anderes als ProcWorks: ``{notProcWorks: true, detail}``).
 *   Endete die Anmeldung, unter der die Anfrage begann, traegt der Fehler
 *   ``sessionExpired: true``, und wo ihn niemand mehr melden soll
 *   ``noticeShown``; hat eine andere sie abgeloest, dazu ``staleSession`` -- die
 *   laufende bleibt dann unberuehrt (``endedSession``). Das gilt auch, wenn der
 *   Server die Anfrage angenommen hat: Ihr Ergebnis geht niemanden mehr an.
 */
async function request(method, path, body, signal) {
  if (typeof Tour !== "undefined") {
    const simulated = Tour.intercept(method, path, body);
    if (simulated) return simulated();
  }
  // Das Token dieser Anfrage: Kommen zwei Ablehnungen gleichzeitig zurueck,
  // hat die erste die Sitzung schon beendet -- die zweite gehoert trotzdem dazu.
  const sentToken = state.token;
  let resp;
  try {
    resp = await fetch(state.apiBase + path, {
      method,
      headers: authHeaders(body !== undefined),
      body: body !== undefined ? JSON.stringify(body) : undefined,
      // „Abmelden“ wartet auf nichts: Wer im selben Moment die Seite verlaesst,
      // naehme die Anfrage sonst mit, und die Sitzung am Server gaelte weiter.
      // Nur hier -- alles andere geht nach dem Verlassen niemanden mehr an.
      keepalive: path === "/auth/logout",
      ...(signal ? { signal } : {}),
    });
  } catch (e) {
    setConnected(false);
    throw unreachableError(0);
  }
  const text = await resp.text();
  // Inzwischen gilt eine andere Anmeldung: Weder Ergebnis noch Absage der
  // vorigen gehoeren hierher -- eine 401 beendete sonst die laufende.
  if (isStaleSession(sentToken) && !CREDENTIAL_PATHS.has(path)) throw endedSession(true);
  let data = null;
  try {
    data = text ? ownKeysOnly(JSON.parse(text)) : null;
  } catch (_e) {
    // Ein Gateway-Fehler des Proxys kommt als HTML oder Klartext: Ausfall.
    if (GATEWAY_STATUSES.has(resp.status)) {
      setConnected(false);
      throw unreachableError(resp.status);
    }
    setConnected(true);
    // 413 als HTML oder Klartext: Ein fremder Proxy vor ProcWorks hat die
    // Anfrage wegen ihrer Groesse abgelehnt -- der Server dahinter ist
    // ProcWorks. Der Katalogtext sagt das, ohne Zahl (die kennt nur der Proxy).
    if (resp.status === 413) {
      throw { status: 413, detail: { code: "REQ.too-large", params: {} } };
    }
    // Keine JSON-Antwort: Hinter der Adresse steht kein ProcWorks-Kern, meist
    // die Weboberflaeche selbst (sonst stuende hier „Unexpected token '<' …“).
    // ``notProcWorks``: ``boot`` zeigt dann „getrennt“.
    throw { notProcWorks: true, detail: `Unter ${state.apiBase} antwortet kein ProcWorks-Server. Die API-Adresse unten in der Seitenleiste pr\u00FCfen (\u00FCblich: ${defaultApiBase()}).` };
  }
  // 502/503/504 ohne ``detail`` des Kerns: der Proxy meldet die stehende API.
  if (GATEWAY_STATUSES.has(resp.status) && !(data && data.detail)) {
    setConnected(false);
    throw unreachableError(resp.status);
  }
  setConnected(true);
  if (!resp.ok) {
    if (isSessionEnd(resp.status, path, sentToken, data && data.detail)) {
      // Demo: Sitzung verloren -- einmal still neu anmelden, statt den
      // Besucher auf einer nackten Anmeldung abzusetzen.
      if (state.demo) {
        recoverDemoSession();
      } else {
        // Idempotent: nur die erste Ablehnung beendet die Sitzung.
        expireSession();
      }
      // Der englische Kernsatz („invalid session“) erreicht nie den Schirm:
      // Jeder Aufrufer, der den Fehler anzeigt, zeigt den Katalogtext. Nennt
      // die Anmeldemaske den Grund schon (oder meldet sich die Demo neu an),
      // legt ``toastError`` keine zweite Meldung daneben (``noticeShown``).
      throw { ...endedSession(false), noticeShown: sessionOver() };
    }
    throw { status: resp.status, detail: data && data.detail };
  }
  return data;
}

/**
 * Pfade, deren 401 nie das Ende der Sitzung meldet: die Anmeldung selbst
 * (falsches Passwort; vorher gab es keine Sitzung) und das Abmelden (raeumt
 * ohnehin ab).
 *
 * Der Passwortwechsel steht bewusst nicht hier: Seine 401 heisst entweder
 * „aktuelles Passwort falsch“ (Kern-Code :data:`INPUT_ERROR_CODES`) oder --
 * ohne diesen Code -- „Sitzung beendet“, wie bei jedem anderen Pfad.
 */
const CREDENTIAL_PATHS = new Set(["/auth/login", "/auth/logout"]);

/**
 * Codes, mit denen der Kern eine 401 als falsche Eingabe einer gueltigen
 * Sitzung kennzeichnet (nicht als Sitzungsende). Unterschieden wird am Code,
 * nie am englischen Satz: ``AUTH.wrong-current-password`` beim
 * Passwortwechsel. Eine 401 ohne solchen Code beendet die Sitzung.
 */
const INPUT_ERROR_CODES = new Set(["AUTH.wrong-current-password"]);

/**
 * Hat der Kern mit dieser Antwort die Sitzung des Clients beendet?
 *
 * Eine 401 heisst: Das mitgeschickte Token gilt nicht (mehr) -- abgelaufen,
 * Passwort zurueckgesetzt, Login geloescht, in einem anderen Tab
 * abgemeldet. Nur mit Token gibt es eine Sitzung, die enden kann (offener
 * Modus: keine). 403 (Recht fehlt) und 409 (Stand ueberholt) sagen nichts
 * ueber die Sitzung.
 *
 * @param {number} status HTTP-Status der Antwort.
 * @param {string} path Pfad der Anfrage ab der API-Basis.
 * @param {string} sentToken das Token, mit dem die Anfrage abging (``""``:
 *   ohne Anmeldung). Massgeblich ist dieses, nicht das aktuelle: Eine
 *   gleichzeitige Ablehnung kann es inzwischen geleert haben.
 * @param {*} [detail] ``detail`` der Antwort (Text oder ``{code, …}``). Traegt
 *   es einen Code aus :data:`INPUT_ERROR_CODES`, meldet die 401 eine falsche
 *   Eingabe und kein Sitzungsende. Fehlt es oder ist es ein blosser Text, gilt
 *   die 401 als Sitzungsende (sicherer Weg: lieber neu anmelden als eine
 *   beendete Sitzung als Tippfehler ausgeben).
 * @returns {boolean} true fuer eine 401 einer Anfrage mit Token ausserhalb
 *   von :data:`CREDENTIAL_PATHS`, die keinen Eingabefehler-Code traegt.
 */
function isSessionEnd(status, path, sentToken, detail) {
  if (status !== 401 || !sentToken || CREDENTIAL_PATHS.has(path)) return false;
  const code = detail && typeof detail === "object" ? detail.code : undefined;
  return !INPUT_ERROR_CODES.has(code);
}

// --- Wozu eine Antwort gehoert -----------------------------------------------
//
// Antworten, Meldungen und Nachfragen einer Sicht gehoeren zu der Anmeldung,
// unter der sie begonnen wurde. Endet die Anmeldung (``closeSession``), enden
// alle noch offenen Anfragen sofort mit einem stillen Fehler, und bis eine neue
// gilt, geht keine weitere hinaus und erscheint nichts (``sessionOver``). Eine
// Sicht, die mitten im Laden stand, laeuft damit noch unter der alten Anmeldung
// zu Ende, statt mit dem Token der naechsten Person weiterzufragen. Der Server
// bearbeitet Abgeschicktes trotzdem -- nur die Antwort verfaellt.

/**
 * Stand der Anmeldung: ``open`` (gilt, auch der Betrieb ohne Anmeldung),
 * ``closed`` (beendet, die Anmeldemaske steht da) oder ``changing`` (wird
 * gerade durch eine andere ersetzt).
 * @type {"open"|"closed"|"changing"}
 */
let sessionPhase = "open";

/** Abbrecher (``reject``) der noch offenen Anfragen dieser Anmeldung. */
const openAnswers = new Set();

/**
 * Ist die Anmeldung beendet und noch keine neue da?
 * @returns {boolean} true zwischen dem Ende der einen und dem Beginn der
 *   naechsten Anmeldung. Nach ``closed`` beginnt sie, sobald ein Token gilt.
 */
function sessionOver() {
  return sessionPhase === "changing" || (sessionPhase === "closed" && !state.token);
}

/**
 * Der Fehler einer Anfrage, deren Anmeldung nicht mehr gilt. ``toastError``
 * zeigt ihn nicht: Die Anmeldemaske nennt den Grund, oder die neue Person geht
 * er nichts an.
 * @param {boolean} replaced true, wenn eine andere Anmeldung sie abgeloest hat
 *   (oder gerade abloest) -- der Fehler traegt dann ``staleSession``.
 * @returns {object} Fehler wie von ``request`` (Status 401, Katalogcode).
 */
function endedSession(replaced) {
  return { status: 401, sessionExpired: true, noticeShown: true, staleSession: replaced,
    detail: { code: "AUTH.session-expired", params: {} } };
}

/**
 * Fuehrt eine Anfrage aus, solange die Anmeldung gilt, unter der sie beginnt
 * (jeder Aufruf von ``api``).
 * @param {function(): Promise<*>} send schickt die Anfrage ab.
 * @param {string} [path] ihr Pfad: An- und Abmelden (:data:`CREDENTIAL_PATHS`)
 *   gehoeren zu keiner Anmeldung und laufen immer zu Ende.
 * @returns {Promise<*>} ihr Ergebnis oder ihr Fehler; endet die Anmeldung
 *   vorher (oder ist sie schon beendet), sofort ``endedSession``.
 */
function withinSession(send, path) {
  if (CREDENTIAL_PATHS.has(path)) return send();
  if (sessionOver()) return Promise.reject(endedSession(sessionPhase === "changing"));
  return new Promise((resolve, reject) => {
    openAnswers.add(reject);
    send().then(resolve, reject).finally(() => openAnswers.delete(reject));
  });
}

/**
 * Beendet die Anmeldung fuer alles, was unter ihr begonnen wurde (Abmelden,
 * ``expireSession``, ``adoptSession``, ``recoverDemoSession``). Ein laufendes
 * Neuzeichnen kommt nicht mehr auf den Schirm. Token und Daten raeumt der
 * Aufrufer.
 * @param {boolean} replaced true, wenn gleich eine andere Anmeldung folgt.
 */
function closeSession(replaced) {
  sessionPhase = replaced ? "changing" : "closed";
  const open = [...openAnswers];
  openAnswers.clear();
  stopConfirmationWatch();
  open.forEach((reject) => reject(endedSession(replaced)));
  discardViewStage();
}

/**
 * Uebernimmt das Token einer neuen Anmeldung -- die eine Stelle dafuer
 * (Passwort, Firmenkonto, Token von Hand, Rollenwechsel und Wiederanmeldung der
 * Demo). Danach ruft der Aufrufer ``boot``.
 *
 * Vorher endet die bisherige (``closeSession``), und einen Augenblick lang gilt
 * keine: Was unter ihr lief, kommt in dieser Zeit zum Ende.
 *
 * Wem die Anmeldung gehoert, steht hier fest, nicht erst mit der Bestaetigung
 * des Servers (``loadPrincipal``): Der Login-Name wird zusammen mit dem Token
 * gemerkt (``SESSION_OWNER_KEY``). Geht die Sitzung vorher verloren, meldet die
 * Demo sonst die vorige Person wieder an (``recoverDemoSession``). Ist es eine
 * andere Person, wird deshalb auch gleich alles von der vorigen verworfen --
 * danach saehe ``loadPrincipal`` keinen Wechsel mehr.
 * @param {string} token das neue Token; ``""`` meldet ohne Token an (offener
 *   Betrieb, geleertes Token-Feld).
 * @param {string} [login] Login-Name, fuer den der Server das Token ausgestellt
 *   hat. Fehlt er (Firmenkonto, Token von Hand: der Client kennt ihn nicht),
 *   gilt niemand als angemeldet, bis ``loadPrincipal`` die Person kennt; der
 *   gemerkte Stand bleibt so lange liegen und wird dort verglichen. Still
 *   wieder angemeldet wird in diesen Betriebsarten niemand (die Demo gibt es
 *   nur mit Passwort-Anmeldung).
 * @returns {Promise<void>}
 */
async function adoptSession(token, login) {
  closeSession(true);
  // Eine Sicht laeuft nach dem Abbruch ohne weitere Wartezeit aus (jede
  // Nachfrage scheitert sofort) -- also vor dem naechsten Zeitgeber.
  await new Promise((resolve) => setTimeout(resolve, 0));
  if (token) localStorage.setItem("authToken", token);
  else if (savedSignInIsOwn()) localStorage.removeItem("authToken");
  state.token = token;
  personUnconfirmed = !!token;
  const current = state.principal && state.principal.subject;
  const samePerson = !!login && (!current || current === login)
    && storageGet(localStorage, SESSION_OWNER_KEY) === login;
  if (!samePerson) state.principal = null;
  if (login && !samePerson) {
    clearToasts();
    resetSessionState();
    storageSet(localStorage, SESSION_OWNER_KEY, login);
  }
  renderUser();
  sessionPhase = "open";
}

/**
 * Darf dieser Tab die gemerkte Anmeldung (``authToken``, ``SESSION_OWNER_KEY``)
 * loeschen?
 *
 * Der Speicher gilt fuer alle Tabs: Hat sich in einem anderen inzwischen jemand
 * angemeldet, gehoert der Eintrag dorthin und bleibt stehen. Zu fragen, solange
 * ``state.token`` noch das eigene Token ist.
 * @returns {boolean} true, wenn dort das eigene Token steht oder keines.
 */
function savedSignInIsOwn() {
  const saved = storageGet(localStorage, "authToken");
  return !saved || saved === state.token;
}

/**
 * Gehoert eine Anfrage zu einer Anmeldung, die inzwischen eine andere abgeloest
 * hat?
 *
 * Eine Anfrage kann noch unterwegs sein, wenn sich jemand abmeldet und sich
 * eine andere Person anmeldet. Ihre 401 sagt nichts ueber die neue Anmeldung und
 * darf sie nicht beenden; auch ihr Erfolg gehoert nicht hierher. Ob das Token
 * von einem Passwort-Login, vom Firmen-Login oder von Hand stammt, ist gleich.
 *
 * @param {string} sentToken das Token, mit dem die Anfrage abging.
 * @returns {boolean} true, wenn dieses Token nicht mehr gilt: Ein anderes hat es
 *   abgeloest oder loest es gerade ab, oder die Person hat sich abgemeldet (dann
 *   meldet auch die Demo niemanden still wieder an).
 */
function isStaleSession(sentToken) {
  return sessionPhase === "changing" || state.token !== sentToken;
}

/**
 * Antwortet unter ``base`` ein ProcWorks-Kern?
 * @param {string} base API-Basisadresse, z. B. "http://localhost/api"
 * @returns {Promise<boolean>} true bei ``GET /health`` mit JSON ``{status: "ok"}``
 */
async function isProcWorksApi(base) {
  try {
    const resp = await fetch(`${base}/health`, { cache: "no-store" });
    const data = await resp.json();
    return !!(data && data.status === "ok");
  } catch (_e) { return false; }
}

/** Laeuft gerade eine Wiederanmeldung der Demo? (nur eine zugleich) */
let demoRecovering = false;

/**
 * Stellt eine verlorene Demo-Sitzung wieder her.
 *
 * Die Demo-Instanz haelt Sitzungen und Daten im Speicher. Startet die Maschine
 * nach einer Leerlaufpause neu, ist beides weg -- der Besucher landete nach
 * ~45 min ohne Hinweis und ohne Demo-Leiste auf der Anmeldung. Hier meldet sich
 * der Client genau die Person wieder an, der das verlorene Token galt, mit dem
 * Passwort der Demo aus ``/auth/config``, und sagt ehrlich, was passiert ist.
 * Hat der Server sie noch nicht bestaetigt (Rollenwechsel im Ausfall, Neuladen),
 * ist es der mit dem Token gemerkte Name (``SESSION_OWNER_KEY``) -- aber nur,
 * wenn das gemerkte Token noch das eigene ist: Sonst gehoert er der Person, die
 * sich in einem anderen Tab angemeldet hat. Scheitert das (eigenes Passwort,
 * unbekannte Person, auch die neue Sitzung sofort abgelehnt), erscheint die
 * normale Anmeldung mit dem Grund (``expireSession``) -- nie jemand anderes.
 * @returns {Promise<boolean>} true, wenn wieder angemeldet
 */
async function recoverDemoSession() {
  if (demoRecovering || !state.demo || !state.demoPassword) { expireSession(); return false; }
  demoRecovering = true;
  const login = (state.principal && state.principal.subject)
    || (savedSignInIsOwn() ? storageGet(localStorage, SESSION_OWNER_KEY) : null);
  // Die alte Sitzung ist zu Ende: Eine Sicht, die noch laedt, fragt waehrend
  // der Wiederanmeldung nicht weiter.
  closeSession(true);
  try {
    const ok = login ? await demoLoginAs(login) : false;
    if (ok === null) return false;  // die Person hat inzwischen selbst gewechselt
    if (!ok) { expireSession(); return false; }
    toast("info", "Die Demo wurde nach einer Pause neu gestartet",
      ["Du bist wieder angemeldet. Was du vorher angelegt hattest, ist zur\u00FCckgesetzt."]);
    await boot();
    return true;
  } finally {
    demoRecovering = false;
  }
}

// Build request headers, attaching the bearer token when the user is logged in.
function authHeaders(hasBody) {
  const headers = idMap();
  if (hasBody) headers["Content-Type"] = "application/json";
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  return headers;
}

const api = {
  get: (p) => withinSession(() => request("GET", p), p),
  post: (p, b) => withinSession(() => request("POST", p, b === undefined ? {} : b), p),
  put: (p, b) => withinSession(() => request("PUT", p, b === undefined ? {} : b), p),
  patch: (p, b) => withinSession(() => request("PATCH", p, b === undefined ? {} : b), p),
  del: (p) => withinSession(() => request("DELETE", p), p),
  raw: (p) => withinSession(async () => {
    const resp = await fetch(state.apiBase + p, { headers: authHeaders(false) });
    if (!resp.ok) throw { status: resp.status, detail: "Export fehlgeschlagen" };
    return resp.text();
  }),
};

/**
 * So lange wartet eine Maske, die waehrenddessen gesperrt ist, auf ihre
 * Antwort. Der Server laesst eine Passwortpruefung hoechstens 30 s warten und
 * rechnet dann; vorgeschaltete Proxys beenden eine Anfrage meist nach 60 s von
 * selbst. Was bis dahin nicht kam, kommt nicht mehr.
 */
const CREDENTIAL_ANSWER_SECONDS = 60;

/**
 * Sendet eine Anmeldung oder einen Passwortwechsel -- wie ``api.post``, aber
 * mit Frist (``CREDENTIAL_ANSWER_SECONDS``).
 *
 * Nur fuer die beiden Masken, die bis zur Antwort gesperrt sind
 * (``guardSubmit``): Bliebe jede Antwort aus, hielfe dort sonst nur Neuladen.
 * Nach der Frist wird die Anfrage abgebrochen; eine spaetere Antwort bewirkt
 * nichts mehr. Beim Passwortwechsel ist dann offen, ob er noch gespeichert
 * wurde -- der Text sagt es. Der Zeitgeber endet mit der Anfrage, auch wenn
 * inzwischen die Sitzung endet.
 *
 * @param {"/auth/login"|"/auth/change-password"} path wohin.
 * @param {object} body die Eingaben.
 * @returns {Promise<*>} die Antwort; wirft wie ``request``, nach der Frist
 *   ``{status: 0, detail: {code}}`` mit ``AUTH.login-no-answer`` bzw.
 *   ``AUTH.change-no-answer``.
 */
async function sendCredentials(path, body) {
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), CREDENTIAL_ANSWER_SECONDS * 1000);
  try {
    return await withinSession(() => request("POST", path, body, stop.signal), path);
  } catch (err) {
    if (!stop.signal.aborted) throw err;
    throw { status: 0, detail: {
      code: path === "/auth/login" ? "AUTH.login-no-answer" : "AUTH.change-no-answer",
      params: { seconds: CREDENTIAL_ANSWER_SECONDS } } };
  } finally {
    clearTimeout(timer);
  }
}

/** Statuscodes, mit denen ein Proxy eine nicht erreichbare API meldet. */
const GATEWAY_STATUSES = new Set([502, 503, 504]);

/**
 * Der Fehler, den ``request`` bei einem Serverausfall wirft.
 *
 * Formuliert wird er im Meldungskatalog (``NET.unreachable``), damit Toast,
 * Fehlerzustand der Sichten und Banner denselben Satz zeigen.
 *
 * @param {number} status HTTP-Status des Proxys (502/503/504) oder 0, wenn
 *   gar keine Antwort kam (Netzfehler, Adresse falsch).
 * @returns {{status: number, unreachable: true, detail: object}} der Fehler.
 */
function unreachableError(status) {
  return {
    status,
    unreachable: true,
    detail: { code: "NET.unreachable", params: { status, base: state.apiBase },
      message: `Keine Verbindung zur API (${state.apiBase})` },
  };
}

/**
 * Hat eine fruehere Anfrage einen Ausfall gemeldet, den die offene Sicht
 * noch nicht durch Neuladen ueberwunden hat? ``pollLiveUpdates`` zeichnet
 * dann nach der Wiederkehr einmal neu, auch ohne neue Revision -- sonst
 * bliebe die waehrend des Ausfalls gezeichnete Sicht bis zum Sichtwechsel
 * stehen.
 */
let outageRedrawPending = false;

/**
 * Setzt die Verbindungsanzeige und merkt einen Ausfall vor.
 *
 * @param {boolean} ok true: der Kern hat geantwortet; false: Ausfall
 *   (Netzfehler oder Gateway-Fehler des Proxys, siehe ``request``).
 */
function setConnected(ok) {
  state.connected = ok;
  if (!ok) outageRedrawPending = true;
  const pill = byId("conn-pill");
  pill.textContent = ok ? "verbunden" : "getrennt";
  pill.className = "pill " + (ok ? "pill-green" : "pill-gray");
}

/**
 * Sagt ein Fehler, dass es das Angefragte (fuer diese Anmeldung) nicht gibt?
 *
 * Nur 404 (geloescht, nie da) und 403 (nicht lesbar) rechtfertigen, einen
 * gemerkten Bezug (Vorgang, Pruefinstanz) zu verwerfen. Jeder andere Fehler --
 * vor allem ein Ausfall (``unreachableError``, 502/503/504) -- sagt nichts ueber
 * das Objekt: Es laeuft auf dem Server vermutlich weiter, die Sicht zeigt dann
 * einen Fehlerzustand und behaelt den Bezug, bis der Server wieder antwortet.
 *
 * @param {*} err Fehler von ``request`` (``{status, detail}``) oder etwas anderes.
 * @returns {boolean} true bei 403/404.
 */
function isGoneError(err) {
  return !!err && (err.status === 403 || err.status === 404);
}

/**
 * Fehlerzustand eines Bereichs, dessen Daten nicht geladen werden konnten.
 *
 * Statt des Leerzustands („Keine offenen Aufgaben“, „✓ Keine offenen
 * Inzidente“), der einen leeren Bestand behaupten wuerde. Text aus dem
 * Meldungskatalog (``describeError``).
 *
 * @param {*} err der gefangene Fehler von ``request``.
 * @param {string} [what] was nicht geladen werden konnte, als Satzanfang
 *   (Standard „Die Liste konnte nicht geladen werden“).
 * @returns {HTMLElement} der Hinweis (Rolle ``alert``).
 */
function loadErrorState(err, what = "Die Liste konnte nicht geladen werden") {
  const d = describeError(err);
  return el("div", { class: "warn-banner load-error", role: "alert" }, `${what}: ${d.title}`);
}

/**
 * Laedt einen Teil einer Sicht und haelt einen Fehler fest, statt ihn zu
 * verschlucken.
 *
 * Die gemeinsame Grundlage fuer „nicht geladen ist nicht leer“: Eine Sicht,
 * die mehrere Abrufe zusammensetzt (Kacheln, Zaehler, Panels), rechnet mit
 * ``value`` weiter, zeigt aber fuer jeden Teil mit ``ok === false`` den
 * Fehlerzustand (``loadErrorState``) bzw. „–“ (``loadedValue``) statt „0“,
 * „keine …“ oder „✓“. Frueher fing jeder Abruf seinen Fehler mit einem leeren
 * Ersatzwert ab, und bei einem Serverausfall behaupteten die Kacheln einen
 * leeren Bestand.
 *
 * @param {function(): Promise<*>} load der Abruf (etwa ``() => api.get(p)``).
 * @param {*} fallback Ersatzwert, mit dem die Sicht nach einem Fehler weiter
 *   rechnet (leere Liste, ``null``); er darf nie als Bestand erscheinen.
 * @returns {Promise<{ok: boolean, value: *, error: *}>} ``ok`` und der Wert
 *   oder ``ok: false``, ``value: fallback`` und der Fehler. Wirft nie.
 */
async function loadPart(load, fallback) {
  try { return { ok: true, value: await load(), error: null }; }
  catch (error) { return { ok: false, value: fallback, error }; }
}

/**
 * Anzeigewert einer Kachel oder eines Zaehlers: „–“, solange die Grundlage
 * nicht geladen ist -- eine „0“ waere eine Behauptung ueber den Bestand.
 *
 * @param {boolean} loaded ob alle Daten, aus denen ``value`` stammt, geladen sind.
 * @param {*} value der gerechnete Wert.
 * @returns {*} ``value`` oder „–“.
 */
function loadedValue(loaded, value) {
  return loaded ? value : "\u2013";
}

/**
 * Banner ueber jeder Sicht, solange der Server nicht erreichbar ist: Die
 * gezeigten Daten koennen veraltet sein (auch zwischengespeicherte, etwa der
 * geladene Vorgang in der Ausfuehrung).
 *
 * @returns {HTMLElement} das Banner.
 */
function outageBanner() {
  return el("div", { class: "warn-banner outage-banner", role: "alert" },
    findingText({ code: "NET.unreachable", params: {} }, { withHint: true })
      + " Die angezeigten Daten können veraltet sein.");
}

// Show the running software version (reported by the API's /health endpoint,
// which reads it from the installed package -- the single source of truth).
function showVersion(version) {
  const el = byId("app-version");
  if (!el) return;
  el.textContent = version ? `ProcWorks v${version}` : "ProcWorks";
}

// --------------------------------------------------------------------------
// Modal
// --------------------------------------------------------------------------

/**
 * Das erste Feld in ``scope``, das den Fokus annimmt und eine Eingabe erlaubt.
 *
 * Uebersprungen werden gesperrte (``disabled``), schreibgeschuetzte
 * (``readonly``) und versteckte (``type="hidden"``) Felder. Ein gesperrtes
 * Feld nimmt ``focus()`` stillschweigend nicht an -- der Fokus blieb dann auf
 * ``<body>``, und Escape erreichte den Dialog nicht. So beginnt etwa eine
 * Aufgabenmaske, deren erstes Feld nur gelesen wird (die
 * Entscheidungsgrundlage), im ersten Feld, das die Person ausfuellen kann.
 *
 * @param {Element} scope der Dialog (oder ein anderer Bereich).
 * @returns {Element|null} das Feld, oder ``null``, wenn es keines gibt (dann
 *   entscheidet der Aufrufer, etwa „Bestaetigen“).
 */
function firstEditableField(scope) {
  return [...scope.querySelectorAll("input, select, textarea")].find((x) =>
    !x.disabled && !x.hasAttribute("disabled")
    && !x.readOnly && !x.hasAttribute("readonly")
    && String(x.getAttribute("type") || "").toLowerCase() !== "hidden") || null;
}

/**
 * Oeffnet den einen Dialog der App (``#modal-root``) und ersetzt dabei einen
 * offenen.
 *
 * @param {string} title Ueberschrift
 * @param {Node} bodyNode Inhalt
 * @param {() => (boolean|undefined|Promise<boolean|undefined>)} onConfirm
 *   Rueckruf des Bestaetigen-Knopfs. Alles ausser ``false`` schliesst danach
 *   den Dialog. **Oeffnet der Rueckruf selbst einen Folgedialog, muss er
 *   ``false`` zurueckgeben** – sonst schliesst dieser Aufruf den Container und
 *   nimmt den Folgedialog mit (so verschwanden die Zugangsdaten eines neuen
 *   Logins ungesehen). Ein Waechter prueft das fuer alle Aufrufer.
 * @param {string} [confirmLabel] Beschriftung des Bestaetigen-Knopfs
 * @param {{cancel?: boolean, danger?: boolean}} [opts]
 *   ``cancel: false`` – Ergebnisdialog: kein „Abbrechen“ (es gibt nichts
 *   abzubrechen) und kein Schliessen per Klick neben den Dialog, damit ein
 *   einmalig gezeigtes Ergebnis (Passwort) nicht versehentlich verschwindet;
 *   Escape und der eine Knopf schliessen weiterhin.
 *   Unabhaengig davon schliesst ein Klick daneben nie einen Dialog, in dem
 *   schon etwas eingegeben wurde (input/change); er zeigt dann einen Hinweis.
 *   ``danger: true`` – zerstoerende Aktion: Knopf als Gefahr gestaltet; ohne
 *   Eingabefelder startet der Fokus auf „Abbrechen“, damit Enter nichts
 *   unwiderruflich ausloest (mit Feldern im ersten Feld).
 * @returns {{modal: HTMLElement, confirmBtn: HTMLElement, close: () => void}}
 *   Zwischen zwei Anmeldungen (``sessionOver``) entsteht der Dialog, kommt aber
 *   nicht auf den Schirm: Er gehoerte noch zur beendeten.
 */
function openModal(title, bodyNode, onConfirm, confirmLabel, opts) {
  const o = opts || {};
  const withCancel = o.cancel !== false;
  const root = byId("modal-root");
  // Wer den Dialog oeffnete, bekommt den Fokus danach zurueck. Kommt
  // der Aufruf aus einem schon offenen Dialog (Dialog ersetzt Dialog), zaehlt
  // dessen Ausloeser, nicht der verschwindende Knopf darin. Hat die
  // Doppelklick-Sperre dem Ausloeser den Fokus entzogen, waehrend er vor dem
  // Dialog noch lud („Erledigen“), zaehlt er trotzdem (``focusOrigin``) --
  // sonst bekam ``<body>`` den Fokus zurueck.
  // Ersetzt wird, wenn schon ein Dialog offen ist -- nicht erst, wenn der
  // Fokus noch darin liegt: Die Doppelklick-Sperre entzieht dem Bestaetigen-
  // Knopf des ersten Dialogs den Fokus, bevor dessen Aktion (etwa nach einer
  // Ablehnung des Kerns) den naechsten Dialog oeffnet. Dann zaehlte der
  // verschwindende Knopf als Ausloeser, und Schliessen gab ``<body>`` den Fokus.
  const replacing = root.children.length > 0 || root.contains(document.activeElement);
  const opener = replacing ? openModal._opener : focusOrigin();
  openModal._opener = opener;
  // Kennung des Ausloesers im Inhalt: Zeichnet eine Laufzeit-Sicht hinter dem
  // Dialog neu, ist der Ausloeser beim Schliessen weg; dann bekommt sein
  // Gegenstueck im neuen Inhalt den Fokus (statt <body>).
  const openerKey = replacing ? dialogOpenerKey : focusKeyOf(opener, byId("content"));
  dialogOpenerKey = openerKey;
  clear(root);
  const close = () => {
    clear(root);
    dialogOpenerKey = null;
    // Sperre sofort aufheben: Der Beobachter meldet sich erst asynchron, und in
    // eine noch ``inert`` gesetzte App laesst sich kein Fokus zurueckgeben.
    syncInert();
    // Ein noch gesperrter Ausloeser nimmt keinen Fokus an; die Sperre gibt
    // ihn nach ihrer Aktion selbst zurueck (``guardAsyncClick``).
    if (opener && opener.isConnected && typeof opener.focus === "function") {
      try { opener.focus(); } catch (_e) { /* nur Komfort */ }
    } else if (openerKey && keepsViewState()) {
      restoreFocusKey(openerKey, byId("content"));
    } else if (openerKey) {
      // Modellier-/Verwaltungssicht: Der Ausloeser im Inhalt ist weg (etwa
      // „Freigeben“, ersetzt durch „Neue Revision“) -- Inhalt statt <body>.
      focusContentFallback();
    } else if (opener && !opener.isConnected) {
      // Ausloeser ausserhalb des Inhalts, der beim Neuzeichnen verschwand --
      // etwa „+ Neu“, „Aus Vorlage“, „BPMN-Import“ in der Kopfleiste nach der
      // Anlage: Das neue Modell steht im Inhalt, also dorthin statt <body>.
      focusContentFallback();
    }
  };
  const confirmBtn = el("button", {
    class: o.danger ? "btn danger" : "btn primary",
    onClick: async () => {
      const ok = await onConfirm();
      if (ok !== false) close();
    },
  }, confirmLabel || "Anwenden");
  const cancelBtn = withCancel ? el("button", { class: "btn ghost", onClick: close }, "Abbrechen") : null;
  // Ein Klick neben den Dialog schliesst ihn nur, solange nichts eingegeben
  // wurde. Vorher verwarf er still einen halb gestalteten Maskenentwurf; jetzt
  // bleibt der Dialog stehen und sagt, wie man bewusst verwirft (Abbrechen/Esc).
  let edited = false;
  const keepHint = el("span", { class: "modal-keep-hint", role: "status" });
  // Fuer Hilfsmittel ein modaler Dialog mit seiner Ueberschrift als Namen.
  const titleId = nextDomId("modal-title");
  const modal = el("div", { class: "modal-backdrop",
      onClick: (e) => {
        if (!withCancel || e.target !== e.currentTarget) return;
        if (edited) {
          keepHint.textContent = "Ungespeicherte Eingaben \u2013 zum Verwerfen \u201EAbbrechen\u201C oder Esc.";
          // Der Klick hat den Fokus aus dem Dialog genommen; ohne ihn erreichte
          // Esc den Dialog nicht mehr (sein Tastenweg haengt am Dialog).
          const back = lastFocus && modal.contains(lastFocus) ? lastFocus
            : firstEditableField(modal) || confirmBtn;
          if (back && typeof back.focus === "function") back.focus();
          return;
        }
        close();
      } },
    el("div", { class: "modal", role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
      el("div", { class: "modal-h" }, el("h3", { id: titleId }, title)),
      el("div", { class: "modal-b" }, bodyNode),
      el("div", { class: "modal-f" }, keepHint, cancelBtn, confirmBtn)));
  const markEdited = () => { edited = true; };
  modal.addEventListener("input", markEdited);
  modal.addEventListener("change", markEdited);
  let lastFocus = null;
  modal.addEventListener("focusin", (e) => { lastFocus = e.target; });
  // Enter bestaetigt den Dialog -- einmal hier fuer alle Aufrufer statt je
  // Dialog.
  // Ausnahmen: mehrzeilige Felder (Enter = Zeilenumbruch), fokussierte Knoepfe
  // und Links (Enter loest deren eigene Aktion aus), Auswahllisten, jede
  // Zusatztaste und laufende IME-Eingaben.
  modal.addEventListener("keydown", (e) => {
    // Escape schliesst wie „Abbrechen“. Der globale Escape-Handler
    // ueberlaesst die Taste bewusst dem offenen Dialog.
    if (e.key === "Escape" && !e.isComposing) { e.preventDefault(); close(); return; }
    // Tab bleibt im Dialog und laeuft im Kreis. ``inert`` sperrt nur die
    // App; Tour-Angebot, Meldungen und Demo-Leiste liegen daneben und haetten
    // den Fokus sonst aus dem Dialog gezogen.
    if (e.key === "Tab") {
      const focusables = [...modal.querySelectorAll(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
        .filter((x) => !x.disabled && x.offsetParent !== null);
      if (!focusables.length) return;
      const first = focusables[0], last = focusables[focusables.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      return;
    }
    if (e.key !== "Enter" || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey || e.isComposing) return;
    const t = e.target;
    const tag = t && t.tagName;
    if (tag === "TEXTAREA" || tag === "BUTTON" || tag === "A" || tag === "SELECT") return;
    e.preventDefault();
    confirmBtn.click();
  });
  if (!sessionOver()) root.appendChild(modal);
  // Fokus in den Dialog: ins erste Feld, sonst auf „Bestaetigen“. Ohne
  // Feld blieb er auf dem Knopf hinter dem Dialog; Tab lief dann nur durch die
  // Seite und erreichte „Abschliessen“ nie. Die Seite dahinter ist waehrend
  // des Dialogs ``inert`` (siehe watchInert), Tab bleibt also im Dialog.
  // Zerstoerende Aktion: Fokus auf „Abbrechen“ – Enter auf einem Knopf loest
  // dessen eigene Aktion aus, also bricht Enter hier ab statt zu loeschen.
  // Nur ein Feld, das den Fokus annimmt: Ein gesperrtes erstes Feld (Lesefeld
  // einer Maske) liess ihn sonst auf <body> (firstEditableField).
  const firstInput = firstEditableField(modal);
  // Mit Eingabefeldern (etwa Pflicht-Anlass) beginnt man dort; ohne Felder
  // landet der Fokus auf „Abbrechen“.
  if (o.danger && cancelBtn && !firstInput) cancelBtn.focus();
  else (firstInput || confirmBtn).focus();
  // Rueckgabe fuer Dialoge, die ihren Bestaetigen-Knopf je nach Eingabe
  // sperren (z. B. der Einfuege-Dialog ohne Diskriminator). Bisherige Aufrufer
  // ignorieren sie.
  return { modal, confirmBtn, close };
}

