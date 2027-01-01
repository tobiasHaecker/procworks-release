// SPDX-License-Identifier: BUSL-1.1
"use strict";

/* ProcWorks - schlanker Web-Client (Roadmap-Schritt 13, Abschnitt 8).
 *
 * Die GUI ist ein reiner Client der headless FastAPI: sie sammelt Intentionen
 * und rendert Zustand. Jede Korrektheitsentscheidung (K/D/Z/A/C/H/F/R/M)
 * trifft ausschliesslich der Kern - hier liegt keine Validierungslogik.
 */

// --------------------------------------------------------------------------
// Navigation + Render-Dispatch
// --------------------------------------------------------------------------

const VIEW_META = {
  __proto__: null,
  model: { title: "Modellieren", sub: "Gef\u00FChrte +-Operationen, live-validiert", fn: viewModel },
  data: { title: "Datensicht", sub: "Datenelemente + Lese/Schreib-Bindung (D/C)", fn: viewData },
  org: { title: "Ressourcensicht", sub: "Organisationsmodell + Bearbeiterregeln (Z/A)", fn: viewOrg },
  run: { title: "Ausf\u00FChrung", sub: "Instanzen starten und Arbeitsliste abarbeiten", fn: viewRun },
  tasks: { title: "Meine Aufgaben", sub: "Deine offenen Aufgaben \u00FCber alle Prozesse, inklusive Vertretung", fn: viewTasks },
  testrun: { title: "Pr\u00FCfinstanz", sub: "Test-Instanz eines Entwurfs im 4-Quadranten-Cockpit durchspielen", fn: viewTestRun },
  monitor: { title: "Monitoring", sub: "Live-Status aktiver Instanzen", fn: viewMonitor },
  integration: { title: "Integration", sub: "Connectoren, Datenanbindung, Automatik & Webhooks", fn: viewIntegration },
  admin: { title: "Administration", sub: "Betrieb: Datensicherung, Wartung & Beispieldaten", fn: viewAdmin },
  help: { title: "Hilfe", sub: "Sichten, Schnellstart je Rolle & Glossar der Regel-Codes", fn: viewHelp },
};

/**
 * Hebt den Navigationseintrag der aktuellen Sicht hervor -- sichtbar
 * (Klasse ``active``) und fuer Screenreader (``aria-current="page"``); alle
 * anderen Eintraege verlieren beides.
 */
function setActiveNav() {
  [...byId("nav").children].forEach((b) => {
    const on = b.dataset.view === state.view;
    b.classList.toggle("active", on);
    if (on) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
}

/**
 * „Zum Inhalt“: setzt den Fokus in den Inhaltsbereich (``#content`` traegt
 * ``tabindex="-1"``). Bewusst per Programm statt ueber den Anker -- die
 * Adresse bleibt unveraendert, ein ``#content`` in der URL stuende sonst bei
 * jedem Neuladen und Teilen mit.
 * @param {Event} e der Klick (Enter auf dem Link)
 */
function skipToContent(e) {
  if (e && typeof e.preventDefault === "function") e.preventDefault();
  const content = byId("content");
  if (content) content.focus();
}

// --- Sicht-Routen (Browser-Verlauf) ----------------------------------------
//
// Jede Hauptsicht steht als Route in der Adresse (``#/tasks``). So wechseln
// Zurueck und Vor des Browsers die Sicht, statt die Anwendung zu verlassen,
// und Neuladen bzw. ein Lesezeichen oeffnen dieselbe Sicht. Die Route traegt
// **nur den Namen der Sicht** -- keine Kennungen von Vorgaengen oder Schemata
// und nie ein Token: Adressen landen in Verlauf, Lesezeichen und Protokollen.
// Was eine Person sehen darf, entscheidet weiter die Rolle (``VIEW_ROLES``,
// ``applyRoleNav``); eine Route auf eine fremde Sicht fuehrt zur Startsicht.

/** Praefix einer Sicht-Route im Fragment der Adresse. */
const ROUTE_PREFIX = "#/";

/**
 * Soll das naechste Abgleichen der Adresse (``syncRoute``) den Eintrag
 * ersetzen statt einen neuen anzulegen? Gesetzt, wenn die Sicht berichtigt
 * wurde (unbekannte Route, fehlendes Recht) -- eine Berichtigung ist kein
 * Schritt, zu dem Zurueck fuehren soll.
 */
let routeReplaceNext = false;

/**
 * Der Sichtname aus einem Adressfragment.
 *
 * @param {string} hash ``location.hash`` (etwa ``"#/tasks"``).
 * @returns {string|null} der Name hinter ``#/`` (auch ein unbekannter --
 *   gepruefte erst ``routeTarget``); ``null``, wenn das Fragment keine Route
 *   ist (leer, ``#content`` des Sprunglinks, ``#`` eines Links).
 */
function routeFromHash(hash) {
  if (typeof hash !== "string" || !hash.startsWith(ROUTE_PREFIX)) return null;
  return hash.slice(ROUTE_PREFIX.length);
}

/**
 * Startsicht der angemeldeten Rolle.
 *
 * Wer Aufgaben bearbeitet, aber nicht modelliert (Bearbeiter), beginnt in
 * „Meine Aufgaben“ -- dort liegt seine Arbeit ueber alle Prozesse; die
 * Ausfuehrung zeigt nur einen Prozess (Entscheidung des Nutzers, QA-Lauf
 * 2026-10). Alle anderen beginnen wie bisher in der ersten Sicht der
 * Menuereihenfolge, die sie sehen duerfen (Modellierer/Admin: Modellieren,
 * Leser: Monitoring). Nur Anzeige -- was erlaubt ist, entscheidet der Kern.
 * @returns {string|null} der Sichtname; ``null`` ohne Anmeldung.
 */
function startViewOfRole() {
  if (hasRole(...VIEW_ROLES.tasks) && !hasRole(...VIEW_ROLES.model)) return "tasks";
  return Object.keys(VIEW_META).find((v) => hasRole(...(VIEW_ROLES[v] || []))) || null;
}

/**
 * Die Sicht, die eine Route tatsaechlich oeffnen darf.
 *
 * Bekannt und erlaubt: diese Sicht. Unbekannt: die gezeigte Sicht, sofern
 * erlaubt, sonst die Startsicht der Rolle. Ohne Recht: die Startsicht der
 * Rolle. Ohne Anmeldung (Start, Anmeldemaske) zaehlt nur „bekannt“ -- das
 * Recht prueft ``applyRoleNav``, sobald die Anmeldung feststeht.
 *
 * @param {string} name Sichtname aus der Route.
 * @returns {string} eine Sicht aus ``VIEW_META``.
 */
function routeTarget(name) {
  const known = (v) => !!v && Object.prototype.hasOwnProperty.call(VIEW_META, v);
  if (!state.principal) return known(name) ? name : (known(state.view) ? state.view : "model");
  const allowed = (v) => known(v) && hasRole(...(VIEW_ROLES[v] || []));
  if (allowed(name)) return name;
  if (!known(name) && allowed(state.view)) return state.view;
  return startViewOfRole() || state.view;
}

/**
 * Uebernimmt die Sicht aus der Adresse (``boot``, vor dem Zeichnen): Neuladen
 * und Lesezeichen oeffnen die Sicht der Route statt der zuletzt gemerkten.
 * Eine unbekannte Route laesst die gemerkte Sicht stehen und wird beim
 * Zeichnen ersetzt. Ohne Route geschieht nichts.
 */
function adoptRouteFromUrl() {
  const name = routeFromHash(location.hash);
  if (name === null) return;
  const view = routeTarget(name);
  if (view !== name) routeReplaceNext = true;
  state.view = view;
}

/**
 * Traegt die gezeigte Sicht in die Adresse ein (``render``).
 *
 * Neuer Verlaufseintrag nur, wenn die Adresse schon eine gueltige Route einer
 * anderen Sicht traegt -- also bei einem echten Sichtwechsel. Ersetzt wird
 * beim ersten Zeichnen (noch keine Route), nach einer Berichtigung
 * (``routeReplaceNext``) und waehrend der gefuehrten Tour (ihre Schritte
 * sollen Zurueck nicht fuellen). Ohne Verlaufs-API (sehr alter Browser) ein
 * No-op.
 */
function syncRoute() {
  const replace = routeReplaceNext;
  routeReplaceNext = false;
  if (typeof history === "undefined" || typeof history.replaceState !== "function") return;
  const target = ROUTE_PREFIX + state.view;
  if (location.hash === target) return;
  const current = routeFromHash(location.hash);
  const tour = typeof Tour !== "undefined" && Tour.running;
  const push = !replace && !tour && current !== null
    && Object.prototype.hasOwnProperty.call(VIEW_META, current);
  try {
    if (push) history.pushState(null, "", target);
    else history.replaceState(null, "", target);
  } catch (_e) { /* Adresse ist Komfort; die Sicht steht trotzdem */ }
}

/**
 * Folgt einer geaenderten Adresse (``popstate``/``hashchange``: Zurueck, Vor,
 * von Hand geaendert): oeffnet die Sicht der Route.
 *
 * Kein Routen-Fragment: nichts tun. Dieselbe Sicht: nur die Adresse
 * berichtigen. Steht ein Dialog offen, bleibt die Sicht (der Dialog arbeitet
 * noch auf ihr) und die Adresse zeigt wieder auf sie. Vor der Anmeldung bzw.
 * waehrend des Starts im Ausfall wird die Sicht nur vorgemerkt. Wie ein Klick
 * ins Menue verwirft der Wechsel Hervorhebungen und den Ruecksprungpunkt.
 * Doppelte Ereignisse (popstate und hashchange) sind harmlos: Beim zweiten
 * stimmt die Sicht schon.
 */
function onRouteChange() {
  const name = routeFromHash(location.hash);
  if (name === null) return;
  const modal = byId("modal-root");
  if (modal && modal.children.length) {
    routeReplaceNext = true;
    syncRoute();
    return;
  }
  const view = routeTarget(name);
  if (view !== name) routeReplaceNext = true;
  if (view === state.view) { syncRoute(); return; }
  state.view = view;
  state.dataFocusNode = null;
  state.staffFocusNode = null;
  state.orgFocusUnit = null;
  state.orgFocusAgents = [];
  state.returnTo = null;
  if ((state.passwordLogin && !state.principal) || state.startPending || awaitsPerson()) return;
  closeMobileNav();
  render();
}

// --- Auth / Login ----------------------------------------------------------

// German labels for the coarse RBAC roles (technical ids stay English).
const ROLE_LABELS = { __proto__: null, admin: "Administrator", modeler: "Modellierer", operator: "Bearbeiter", viewer: "Leser" };

// Which roles may see each navigation view. In open dev mode the principal
// holds every role, so the full UI stays visible exactly as before.
const VIEW_ROLES = {
  __proto__: null,
  model: ["modeler", "admin"],
  data: ["modeler", "admin"],
  org: ["modeler", "admin"],
  run: ["operator", "modeler", "admin"],
  tasks: ["operator", "modeler", "admin"],
  testrun: ["modeler", "admin"],
  monitor: ["viewer", "operator", "modeler", "admin"],
  integration: ["modeler", "admin"],
  admin: ["admin"],
  help: ["viewer", "operator", "modeler", "admin"],
};

function currentRoles() {
  return (state.principal && state.principal.roles) || [];
}

function hasRole(...allowed) {
  const roles = currentRoles();
  return allowed.some((r) => roles.includes(r));
}

// Fetch the verified identity from the API (/auth/me). On 401 the token is
// invalid; we drop it and fall back to anonymous so the UI stays usable.
// Gehoeren die gemerkten Sitzungsdaten einem anderen Login (SESSION_OWNER_KEY)
// – Wechsel nach abgelaufener Sitzung, Neuladen nach fremder Anmeldung,
// Rollenwechsel der Demo –, werden sie verworfen (resetSessionState). Derselbe
// Login behaelt sie, damit ein Neuladen die Arbeit nicht verliert. Kennt der
// Client den Namen schon beim Anmelden, hat ``adoptSession`` das erledigt.
// Gemerkt wird der bestaetigte Name nur zur eigenen Anmeldung: Gehoert das
// gespeicherte Token einem anderen Tab, bleibt auch dessen Name stehen.
// Antwortet der Kern (Person oder 401), steht die Person fest
// (``personUnconfirmed``); jeder andere Fehler laesst das offen.
// Rueckgabe: false, wenn inzwischen eine andere Anmeldung gilt (deren eigener
// Start prueft sie; dieser hier ist hinfaellig), sonst true.
async function loadPrincipal() {
  const before = state.principal && state.principal.subject;
  try {
    state.principal = await api.get("/auth/me");
    personUnconfirmed = !state.principal;
    const subject = (state.principal && state.principal.subject) || "";
    const owner = storageGet(localStorage, SESSION_OWNER_KEY);
    // Anderer Login: Meldungen der vorigen Person gehoeren nicht hierher.
    if (state.principal && (before || owner || subject) !== subject) clearToasts();
    if (state.principal && owner !== subject) {
      // Kein Eintrag (null) ist ebenfalls fremd: Er fehlt nach dem Abmelden
      // (dann ist ohnehin alles leer) und bei Altbestand aus der Zeit vor der
      // Bindung, dessen Herkunft unbekannt ist.
      resetSessionState();
      if (savedSignInIsOwn()) storageSet(localStorage, SESSION_OWNER_KEY, subject);
    }
  } catch (err) {
    // Die Absage galt einem Token, das inzwischen ersetzt ist: Die Anmeldung,
    // die jetzt gilt, prueft ihr eigener Aufruf.
    if (err && err.staleSession) return false;
    state.principal = null;
    // 401: Diese Anmeldung gilt nicht (Token geleert, ungueltig, abgelaufen).
    // Dann gehoert der gemerkte Stand niemandem mehr, der hier sitzt – sonst
    // zeichnete etwa die Ausfuehrung den Vorgang der vorigen Person weiter.
    // Ein Netzfehler (kein status) laesst ihn stehen: Die Person ist dieselbe.
    if (err && err.status === 401) {
      personUnconfirmed = false;
      resetSessionState();
      if (savedSignInIsOwn()) {
        try { localStorage.removeItem(SESSION_OWNER_KEY); } catch (_e) { /* nur Komfort */ }
      }
    }
    if (err && err.status === 401 && state.token && !demoRecovering) {
      toast("err", "Anmeldung fehlgeschlagen", ["Token ung\u00FCltig \u2013 bitte erneut anmelden."]);
    }
  }
  renderUser();
  applyRoleNav();
  return true;
}

// Ask the API which login UI to present (open/token/password). In password mode
// the SPA gates the whole app behind a login screen; the manual token field is
// hidden because the server issues session tokens via /auth/login.
async function loadAuthConfig() {
  try {
    const cfg = await api.get("/auth/config");
    state.authMode = cfg.mode || "open";
    state.passwordLogin = !!cfg.password_login;
    // Demo-only conveniences (absent/false outside PROCWORKS_DEMO_MODE).
    state.demo = !!cfg.demo;
    state.demoPassword = cfg.demo_password || "";
    state.demoAutologin = cfg.demo_autologin || "";
    state.demoLogins = Array.isArray(cfg.demo_logins) ? cfg.demo_logins : [];
    state.demoFeedbackUrl = cfg.demo_feedback_url || "";
    // OIDC-Redirect-Login (JWT-Modus, Opt-in per Server-Konfiguration):
    // nur wenn alle drei Angaben da sind, bietet die SPA den Firmen-Login an.
    state.oidc = (cfg.mode === "jwt" && cfg.oidc_authorize_url && cfg.oidc_token_url && cfg.oidc_client_id)
      ? { authorizeUrl: cfg.oidc_authorize_url, tokenUrl: cfg.oidc_token_url,
          clientId: cfg.oidc_client_id, scopes: cfg.oidc_scopes || "openid profile email" }
      : null;
  } catch (_e) {
    state.authMode = "open";
    state.passwordLogin = false;
    state.demo = false;
    state.demoPassword = "";
    state.demoAutologin = "";
    state.demoLogins = [];
    state.demoFeedbackUrl = "";
    state.oidc = null;
  }
  syncTokenField();
}

/**
 * Zeigt das Token-Feld der Seitenleiste nur, wo es gebraucht wird: nicht bei
 * Passwort-Anmeldung und nicht, solange der Start wartet -- dann sagt erst die
 * Serverkonfiguration, ob es noetig ist, und der Ausweg ist „Abmelden“.
 */
function syncTokenField() {
  const tokenField = byId("token-field");
  if (tokenField) tokenField.style.display = state.passwordLogin || state.startPending ? "none" : "";
}

// --- OIDC-Redirect-Login (Opt-in) ------------------------------------------
// Authorization Code + PKCE, komplett im Client: der Kern rendert weiterhin
// keinen IdP-spezifischen Fluss, er reicht nur die konfigurierten Endpunkte
// über /auth/config durch. Ohne Konfiguration bleibt das Token-Feld der
// dokumentierte Weg. PKCE (S256) statt Client-Secret: die SPA ist ein
// öffentlicher Client; Verifier und State leben nur im sessionStorage des
// laufenden Anmeldevorgangs.

function _oidcRandom() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return _b64url(bytes);
}

function _b64url(bytes) {
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Die eigene Rücksprung-Adresse: Origin + Pfad ohne Query/Fragment. Muss beim
// IdP als Redirect-URI des Clients registriert sein.
function _oidcRedirectUri() {
  return location.origin + location.pathname;
}

async function startOidcLogin() {
  if (!state.oidc) return;
  const verifier = _oidcRandom();
  const stateVal = _oidcRandom();
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  const challenge = _b64url(new Uint8Array(digest));
  sessionStorage.setItem("oidcVerifier", verifier);
  sessionStorage.setItem("oidcState", stateVal);
  const q = new URLSearchParams({
    response_type: "code",
    client_id: state.oidc.clientId,
    redirect_uri: _oidcRedirectUri(),
    scope: state.oidc.scopes,
    state: stateVal,
    code_challenge: challenge,
    code_challenge_method: "S256",
  });
  location.assign(state.oidc.authorizeUrl + (state.oidc.authorizeUrl.includes("?") ? "&" : "?") + q.toString());
}

// Rücksprung vom IdP: ?code=…&state=… gegen den Verifier einlösen. Liefert
// true, wenn ein Token übernommen wurde; räumt Query-Parameter und Merker in
// jedem Fall (auch ein abgebrochener Versuch hinterlässt keinen Zustand).
async function completeOidcLogin() {
  const params = new URLSearchParams(location.search);
  const code = params.get("code");
  const returnedState = params.get("state");
  if (!code || !state.oidc) return false;
  const verifier = sessionStorage.getItem("oidcVerifier");
  const expected = sessionStorage.getItem("oidcState");
  sessionStorage.removeItem("oidcVerifier");
  sessionStorage.removeItem("oidcState");
  history.replaceState(null, "", _oidcRedirectUri());
  if (!verifier || !expected || returnedState !== expected) {
    toast("err", "Anmeldung abgebrochen", ["Der Rücksprung passt nicht zum gestarteten Anmeldevorgang (State-Prüfung)."]);
    return false;
  }
  try {
    const res = await fetch(state.oidc.tokenUrl, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        code,
        redirect_uri: _oidcRedirectUri(),
        client_id: state.oidc.clientId,
        code_verifier: verifier,
      }).toString(),
    });
    if (!res.ok) throw new Error("token endpoint " + res.status);
    const body = await res.json();
    if (!body.access_token) throw new Error("kein access_token in der Antwort");
    await adoptSession(String(body.access_token));
    return true;
  } catch (err) {
    toast("err", "Anmeldung fehlgeschlagen", ["Der Identitätsanbieter hat den Code nicht eingelöst.", String(err && err.message || err)]);
    return false;
  }
}

// Vollbild-Anmeldekarte des JWT-Modus mit konfiguriertem Firmen-Login. Der
// manuelle Weg (Token ins Seitenleisten-Feld) bleibt als Ausweich erhalten.
function showOidcLoginOverlay() {
  const card = el("div", { class: "auth-card" },
    authBrand("Anmeldung über Ihren Firmen-Identitätsanbieter."),
    loginNotice ? el("div", { class: "auth-notice", role: "status" }, loginNotice) : null,
    el("button", { class: "btn primary", onClick: () => startOidcLogin() },
      "Über Firmenkonto anmelden"),
    el("p", { class: "auth-hint", style: "margin-top:10px" },
      "Alternativ können Sie ein Zugangs-Token direkt in das Feld „API-Token“ der Seitenleiste eintragen. ",
      el("a", { href: "#", onClick: (e) => {
        e.preventDefault();
        sessionPhase = "open";  // bewusst ohne Anmeldung weiter
        hideOverlay();
      } }, "Ohne Anmeldung fortfahren")));
  showOverlay(card);
}

/**
 * Der Ausweg der gezeigten Karte (``showOverlay``), sonst ``null``: Anmeldung
 * und Pflichtwechsel haben keinen. Escape ruft ihn auf (``wireNav``).
 */
let overlayCancel = null;

/**
 * Liegt eine Karte (Anmeldung, Passwortwechsel) ueber der App? Tasten gehoeren
 * dann ihr, nie der Sicht dahinter.
 * @returns {boolean} true, solange eine Karte gezeigt wird.
 */
function overlayOpen() {
  const root = byId("auth-overlay");
  return !!root && root.children.length > 0;
}

/**
 * Wartet die gezeigte Karte auf die Antwort zu ihrem Absenden (``guardSubmit``)?
 * Solange die Anmeldung gilt, nimmt oder ersetzt sie dann niemand, auch kein
 * Start im Hintergrund (``boot``): Ihr Ergebnis haette keinen Ort. Endet die
 * Sitzung, endet auch das Warten, und die Anmeldemaske kommt.
 * @returns {boolean} true, solange ihr Absende-Knopf ``aria-busy`` traegt.
 */
function overlayWaits() {
  const root = byId("auth-overlay");
  return !!root && !!root.querySelector("[aria-busy]");
}

/**
 * Zeigt eine Karte (Anmeldung, Passwortwechsel, Firmenkonto) bildschirmfuellend
 * ueber der App.
 *
 * Die Karte ist ein modaler Dialog fuer Hilfsmittel: ``role=dialog``,
 * ``aria-modal`` und als Name die Ueberschrift aus ``authBrand``
 * (``#auth-title``); die App dahinter ist ohnehin ``inert`` (``watchInert``).
 *
 * @param {HTMLElement} card die Karte; ihre Rollen-Attribute werden gesetzt.
 * @param {() => void} [onCancel] schliesst die Karte ohne Folgen (Escape).
 *   Ohne ihn laesst sie sich nicht verlassen; der Ausweg einer vorher
 *   gezeigten Karte gilt nie fuer die neue.
 */
function showOverlay(card, onCancel) {
  const root = byId("auth-overlay");
  clear(root);
  overlayCancel = onCancel || null;
  card.setAttribute("role", "dialog");
  card.setAttribute("aria-modal", "true");
  if (card.querySelector("h2")) card.setAttribute("aria-labelledby", "auth-title");
  root.appendChild(card);
  root.style.display = "grid";
}

function hideOverlay() {
  const root = byId("auth-overlay");
  clear(root);
  overlayCancel = null;
  root.style.display = "none";
}

function authBrand(subtitle) {
  return el("div", { class: "auth-brand" },
    el("div", { class: "logo" }, "CbC"),
    el("div", {},
      el("h2", { id: "auth-title" }, "ProcWorks"),
      el("div", { class: "auth-hint" }, subtitle)));
}

/**
 * Der Satz fuer eine zu grosse Anfrage der Anmelde- oder Passwortmaske.
 *
 * Wer immer sie ablehnte (Kern, mitgelieferter Webserver, fremder Proxy) und
 * in welcher Form: Hier kann nur ein Feld zu viel enthalten.
 * @returns {string} Text samt Rat aus dem Meldungskatalog
 */
function credentialsTooLargeText() {
  return findingText({ code: "AUTH.input-too-large", params: {} }, { withHint: true });
}

/**
 * Meldung der Anmeldemaske zu einer gescheiterten Anmeldung.
 *
 * - 401: falsche Eingabe -- ein einheitlicher Satz, der nicht verraet, ob es
 *   den Login gibt.
 * - 429: Drosselung im Kern -- der Kern nennt die Wartezeit auf Deutsch, der
 *   Text wird unveraendert gezeigt.
 * - 413: ``credentialsTooLargeText``.
 * - Absage mit Code (etwa ein zu langer Login-Name oder ein zu langes
 *   Passwort, 422): der Text des Meldungskatalogs, der sagt, was zu tun ist.
 * - alles andere: „Anmeldung fehlgeschlagen.“ -- nie ein Rohtext des Servers.
 *
 * @param {*} err Der gefangene Fehler (typisch ``{status, detail}`` aus
 *   ``request``).
 * @returns {string} Der anzuzeigende Satz.
 */
function loginErrorText(err) {
  if (err && err.status === 413) return credentialsTooLargeText();
  if (err && err.status === 401) return "Login oder Passwort ist falsch.";
  if (err && err.status === 429 && typeof err.detail === "string") return err.detail;
  if (err && err.detail && err.detail.code) return describeError(err).title;
  return "Anmeldung fehlgeschlagen.";
}

// Full-screen login: exchange username + password for a session token, store it
// and continue booting. A forced password change is handled right after.
// Solange eine Anmeldung laeuft (bei vielen zugleich bis zu 30 s), ist der Knopf
// gesperrt und sagt es; ein zweites Enter stellte sich sonst noch einmal an.
// Ohne jede Antwort endet das nach einer Minute (``sendCredentials``).
function showLoginOverlay() {
  // Live-Region: Ein Screenreader sagt die Meldung an, sobald sie erscheint;
  // das Passwortfeld verweist auf sie (``aria-describedby``).
  const errBox = el("div", { class: "auth-err", id: "login-err", role: "alert" });
  const loginInput = el("input", { type: "text", id: "login-name", autocomplete: "username", placeholder: "vorname.nachname" });
  const pwInput = el("input", { type: "password", id: "login-pw", autocomplete: "current-password",
    placeholder: "Passwort", "aria-describedby": "login-err" });
  const submit = async (e) => {
    if (e) e.preventDefault();
    errBox.textContent = "";
    markInvalid(pwInput, false);
    const login = loginInput.value.trim();
    try {
      const res = await sendCredentials("/auth/login", { login, password: pwInput.value });
      await adoptSession(res.token, login);
      loginNotice = "";
      if (res.must_change) {
        showChangePasswordOverlay(true);
      } else {
        hideOverlay();
        await boot();
      }
    } catch (err) {
      errBox.textContent = loginErrorText(err);
      // Nur eine echte Absage (401) sagt etwas ueber die Eingabe; Drosselung
      // und Ausfall markieren das Feld nicht.
      markInvalid(pwInput, !!(err && err.status === 401));
    }
  };
  const send = el("button", { class: "btn primary", type: "submit" }, "Anmelden");
  const status = el("span", { class: "sr-only", role: "status" });
  const form = el("form", { onSubmit: guardSubmit(send, status, "Anmeldung läuft …", submit) },
    el("label", { class: "field" }, "Login", loginInput),
    el("label", { class: "field" }, "Passwort", pwInput),
    errBox, status, send);
  // Nach dem Ende einer Sitzung: warum die Maske kommt (``expireSession``).
  const notice = loginNotice
    ? el("div", { class: "auth-notice", role: "status" }, loginNotice) : null;
  const card = el("div", { class: "auth-card" },
    authBrand("Bitte melden Sie sich an."), notice, form,
    el("p", { class: "auth-disclaimer" },
      "Nutzung auf eigenes Risiko. ProcWorks wird ohne jede Gewährleistung und ",
      "ohne jede Haftung bereitgestellt – für keinerlei Schäden an Systemen, ",
      "Daten oder Prozessen. ",
      el("a", {
        href: DISCLAIMER_URL,
        target: "_blank", rel: "noopener",
      }, "Haftungsausschluss")));
  showOverlay(card);
  setTimeout(() => loginInput.focus(), 0);
}

/**
 * Laesst dieser Fehler offen, ob der Passwortwechsel gespeichert ist?
 *
 * „Nichts geaendert“ sagen nur zwei Antworten: eine lesbare Absage des Kerns
 * (eine HTTP-Antwort mit seinem ``detail``) und eine 413, auch ganz ohne Rumpf
 * -- wer immer sie gibt, hat die Anfrage nicht angenommen, und der Kern fuehrt
 * fuer eine abgelehnte oder unvollstaendige nichts aus. Alles andere ist offen,
 * was immer es war (keine Antwort, Abriss auch mitten im Rumpf, Seite oder
 * leerer Rumpf einer Zwischenstation mit jedem anderen Status, eine gewoehnliche
 * Ausnahme): Das neue Passwort kann dann schon gelten und jede andere Sitzung
 * beendet sein. Im Zweifel „offen“ ist hier die sichere Richtung.
 *
 * Von den lesbaren Absagen laesst es allein ``DB.outcome-unknown`` offen (die
 * Datenbankverbindung brach beim Commit ab). Der Kern speichert den Wechsel in
 * einer Arbeitseinheit; jede andere Absage entsteht vor deren Commit oder nimmt
 * sie zurueck, und nach dem Commit leert der Endpunkt nur noch den
 * Fehlversuchszaehler und antwortet 204. Bekommt er danach einen Schritt, der
 * scheitern kann, gehoert dessen Absage hierher.
 *
 * Bekannte Grenze: Das gilt je Anfrage. Reisst eine wiederverwendete Verbindung
 * ab, sendet der Browser die Anfrage unter Umstaenden von selbst noch einmal;
 * der Client sieht dann nur die Absage der Wiederholung („Aktuelles Passwort
 * ist falsch“), obwohl die erste gespeichert hat.
 *
 * @param {*} err Fehler aus ``sendCredentials("/auth/change-password", …)``;
 *   das Ende der Sitzung (``sessionExpired``) behandelt der Aufrufer vorher.
 * @returns {boolean} false nur fuer eine 413 und eine lesbare Absage ausser dieser einen.
 */
function passwordChangeMayBeStored(err) {
  if (err && err.status === 413) return false;
  // ``unreachable``/``notProcWorks`` und die Frist (Status 0) tragen ein
  // ``detail`` des Clients, nicht des Kerns.
  const refused = !!(err && err.status && err.detail && !err.unreachable && !err.notProcWorks);
  return !refused || err.detail.code === "DB.outcome-unknown";
}

/**
 * Dialog zum Aendern des eigenen Passworts. Nach dem Erfolg gilt die Sitzung
 * weiter, und ``boot`` laedt die Anwendung.
 *
 * Der freiwillige Dialog hat „Abbrechen“ (auch Escape): Er schliesst ohne
 * Folgen, auch solange der Kern den Wechsel nach zu vielen falschen Eingaben
 * gesperrt haelt.
 *
 * Nur solange ein Wechsel unterwegs ist, sind „Speichern“ (``guardSubmit``) und
 * „Abbrechen“ gesperrt: Sein Ergebnis steht immer in dieser Karte -- eine
 * Meldung ohne ihren Dialog haette keinen verlaesslichen Ort. Ohne jede Antwort
 * endet das nach einer Minute (``sendCredentials``). Blieb offen, ob gespeichert
 * ist (``passwordChangeMayBeStored``), sagt die Karte das und markiert kein Feld.
 *
 * @param {boolean} forced true fuer den Pflichtwechsel eines Erstpassworts:
 *   kein „Abbrechen“ -- vor dem eigenen Passwort laesst der Kern nichts zu.
 */
function showChangePasswordOverlay(forced) {
  // Wie bei der Anmeldung: Meldung als Live-Region, Felder verweisen auf sie.
  const errBox = el("div", { class: "auth-err", id: "pw-change-err", role: "alert" });
  const described = { "aria-describedby": "pw-change-err" };
  // Nur der freiwillige Dialog laesst sich verlassen. Abbrechen schliesst ihn
  // wie ``openModal``: nichts senden, nichts neu laden, Fokus zum Ausloeser.
  const opener = forced ? null : focusOrigin();
  const cancel = () => {
    if (overlayWaits()) return;
    hideOverlay();
    syncInert();  // sofort: eine noch ``inert`` gesetzte App nimmt keinen Fokus an
    if (opener && opener.isConnected && typeof opener.focus === "function") opener.focus();
    else focusContentFallback();
  };
  const curInput = el("input", { type: "password", autocomplete: "current-password", placeholder: "Aktuelles Passwort", ...described });
  const newInput = el("input", { type: "password", autocomplete: "new-password", placeholder: "Neues Passwort (min. 8 Zeichen)", ...described });
  const repInput = el("input", { type: "password", autocomplete: "new-password", placeholder: "Neues Passwort wiederholen", ...described });
  const leave = forced ? null
    : el("button", { class: "btn ghost", type: "button", onClick: cancel }, "Abbrechen");
  /**
   * Sendet den Wechsel; bis zur Antwort ist auch „Abbrechen“ gesperrt. Ein
   * gesperrter Knopf gibt den Fokus an ``<body>`` ab -- liegt er nicht in einem
   * Feld, haelt ihn deshalb die Karte, danach bekommt ihn „Speichern“
   * (``guardSubmit``).
   */
  const send = async () => {
    if (leave) leave.setAttribute("disabled", "");
    if (![curInput, newInput, repInput].includes(document.activeElement)) card.focus();
    try {
      await sendCredentials("/auth/change-password", {
        current_password: curInput.value,
        new_password: newInput.value,
      });
    } finally {
      if (leave) leave.removeAttribute("disabled");
    }
  };
  const submit = async (e) => {
    if (e) e.preventDefault();
    errBox.textContent = "";
    [curInput, newInput, repInput].forEach((i) => markInvalid(i, false));
    if (newInput.value !== repInput.value) {
      errBox.textContent = "Die Passw\u00F6rter stimmen nicht \u00FCberein.";
      markInvalid(repInput, true);
      return;
    }
    try {
      await send();
    } catch (err) {
      // Sitzung beendet (401 ohne Eingabefehler-Code): ``request`` hat die
      // Anmeldemaske schon an die Stelle dieses Dialogs gesetzt -- hier
      // nichts mehr melden oder markieren.
      if (err && err.sessionExpired) return;
      if (passwordChangeMayBeStored(err)) {
        // Der Text der Ursache („konnte nicht gespeichert werden“) waere hier
        // womoeglich falsch; nur der zur Frist sagt selbst, was offen ist.
        const late = !!(err && err.detail && err.detail.code === "AUTH.change-no-answer");
        errBox.textContent = describeError(late ? err
          : { detail: { code: "AUTH.change-outcome-open", params: {} } }).title;
        return;
      }
      // Der Kern nennt den konkreten Grund (``PW.too-short``/``PW.unchanged``,
      // 401 ``AUTH.wrong-current-password``, 422 ``AUTH.password-too-long``);
      // formuliert wird im Meldungskatalog wie jede andere Absage. Eine 401
      // sagt nur mit dem Code des falschen Passworts etwas ueber die Eingabe.
      // Eine 413 kann ohne ``detail`` kommen.
      const code = err.detail && err.detail.code;
      const wrongCurrent = err.status === 401 && code === "AUTH.wrong-current-password";
      const worded = err.status === 400 || wrongCurrent || (err.status !== 401 && !!code);
      if (err.status === 413) errBox.textContent = credentialsTooLargeText();
      else {
        errBox.textContent = worded
          ? describeError(err).title
          : "\u00C4nderung fehlgeschlagen.";
      }
      // 400: das neue Passwort genuegt der Richtlinie nicht; 401 (mit Code):
      // das aktuelle ist falsch; zu lang: das Feld, das der Kern nennt.
      // Andere Fehler sagen nichts ueber die Eingaben.
      const tooLong = code === "AUTH.password-too-long"
        ? (err.detail.params || {}).field : null;
      if (err.status === 400 || tooLong === "new_password") markInvalid(newInput, true);
      if (wrongCurrent || tooLong === "current_password") markInvalid(curInput, true);
      return;
    }
    hideOverlay();
    toast("ok", "Passwort ge\u00E4ndert", ["Sie sind jetzt angemeldet."]);
    await boot();
  };
  const subtitle = forced
    ? "Bitte vergeben Sie ein eigenes Passwort."
    : "Passwort \u00E4ndern.";
  const save = el("button", { class: "btn primary", type: "submit" }, "Speichern");
  const status = el("span", { class: "sr-only", role: "status" });
  const form = el("form", { onSubmit: guardSubmit(save, status, "Wird gespeichert …", submit) },
    el("label", { class: "field" }, "Aktuelles Passwort", curInput),
    el("label", { class: "field" }, "Neues Passwort", newInput),
    el("label", { class: "field" }, "Wiederholen", repInput),
    errBox, status,
    forced ? save : el("div", { class: "btn-row" }, leave, save));
  const card = el("div", { class: "auth-card", tabindex: "-1" }, authBrand(subtitle), form);
  showOverlay(card, forced ? null : cancel);
  setTimeout(() => curInput.focus(), 0);
}

/**
 * localStorage-Schluessel: Login (``principal.subject``), dem das gemerkte Token
 * (``authToken``) und die gemerkten Sitzungsdaten gehoeren (Pruefinstanz-Auswahl
 * u. ae.). Geschrieben mit dem Token (``adoptSession``) bzw. sobald der Server
 * die Person nennt; meldet sich jemand anderes an, werden diese Daten dabei
 * verworfen, statt uebernommen.
 */
const SESSION_OWNER_KEY = "sessionOwner";

/**
 * localStorage-Schluessel, die an der angemeldeten Person haengen und beim
 * Sitzungswechsel verworfen werden (``resetSessionState``): ``agentId`` ist
 * die in „Meine Aufgaben“ gewaehlte Person – sonst oeffnete die naechste
 * Anmeldung ohne eigene Bearbeiter-Zuordnung direkt deren Liste. Wer einen
 * neuen personenbezogenen Schluessel einfuehrt, traegt ihn hier ein.
 */
const SESSION_STORAGE_KEYS = ["agentId"];

/**
 * Verwirft alles, was an der Anmeldung der vorigen Person haengt.
 *
 * Zweck: Nach einem Abmelden oder Login-Wechsel im selben Browser darf die
 * naechste Person in keiner Sicht Daten der vorigen sehen. Der zuletzt
 * geladene Vorgang stand sonst samt Instanzdaten weiter in der Ausfuehrung,
 * obwohl der Kern ihn der neuen Person verweigert (er liest einzelne Vorgaenge
 * nur fuer Beteiligte).
 *
 * Geleert werden: der geladene Vorgang und seine Arbeitsliste (auch der fuer
 * ein Neuladen gemerkte Vorgang, ``forgetInstance``), die
 * Pruefinstanz-Auswahl (auch ihr localStorage-Spiegel), das
 * Personenverzeichnis, Schema-Liste/-Namen und das geladene Schema samt
 * Validierung und Hinweisen (``boot`` laedt sie mit den Rechten der neuen
 * Person neu), Verbindungsstatus der Konnektoren, Fokus-/Ruecksprung-Marken,
 * die Basis fuer „neue Aufgabe eingetroffen“, offene Dialoge, Tour-Angebot
 * und laufende Tour (``Tour.dismiss``), Lizenzstand, Filter und
 * Zwischenspeicher einzelner Sichten, der gezeichnete Seiteninhalt sowie
 * Modellauswahl, Personenangabe und Demo-Leiste ausserhalb davon. Jedes Feld
 * von ``state`` ist hier geleert oder in ``test_web_session_leftovers.py`` als
 * Einstellung eingeordnet.
 * Ein laufendes Zeichnen einer Laufzeit-Sicht (auch das erste nach einem
 * Sichtwechsel) wird verworfen, ein vorgemerkter weiterer Lauf entfaellt.
 *
 * Bewusst erhalten: gewaehlte Sicht und gewaehlter Prozess (``view``,
 * ``schemaId``) – sie tragen selbst keine Daten; der Prozess wird beim
 * naechsten ``boot`` mit den Rechten der neuen Person nachgeladen, und eine
 * fuer sie gesperrte Sicht faengt ``applyRoleNav`` ab. Ebenso reine
 * Darstellungswahl (Farbschema, Menue, Modellier-Oberflaeche).
 *
 * Keine Parameter, kein Rueckgabewert; ohne DOM (Tests) laeuft es ebenfalls.
 */
function resetSessionState() {
  // Tour-Angebot und laufende Tour gehoeren zur Sitzung (sie lagen sonst ueber
  // der Anmeldemaske); zuerst, damit kein Tour-Code den Zustand danach anfasst.
  if (typeof Tour !== "undefined") Tour.dismiss();
  discardSchemaLoads();  // ein noch ladendes Modell gehoert zur alten Sitzung
  state.instanceIds = [];
  state.instanceId = null;
  state.instance = null;
  state.worklist = null;
  state.testInstanceId = null;
  state.testInstance = null;
  state.testStarter = null;
  state.testAgentA = null;
  state.testAgentB = null;
  persistTestState();
  state.simulation = null;
  state.agentDirectory = idMap();
  agentDirectoryLoad = { at: 0, pending: null };
  state.schemaIds = [];
  state.schemaNames = idMap();
  state.schemaVersions = idMap();
  state.schemaLifecycle = idMap();
  state.schemaRevisionOf = idMap();
  state.schema = null;
  state.instanceSchema = null;
  state.validation = null;
  state.hints = [];
  state.migrationReport = null;
  state.connectorStatus = idMap();
  state.revision = 0;
  state.selectedNode = null;
  state.dataFocusNode = null;
  state.staffFocusNode = null;
  state.returnTo = null;
  state.dataElemFocus = null;
  state.orgFocusUnit = null;
  state.orgFocusAgents = [];
  state.cardFocusSection = null;
  state.conformanceSchema = null;
  state.monitorFilter = null;
  state.migrationTargetCache = null;
  state.license = null;
  state.licenseAgents = null;
  state._licenseSig = null;
  lastContentFocus = null;
  taskAlert = { agentId: null, keys: new Set(), primed: false };
  forgetInstance();
  // Gemerkte Werte, die an der Person haengen (die Pruefinstanz-Schluessel
  // raeumt persistTestState oben ab). Reine Darstellungswahl bleibt.
  SESSION_STORAGE_KEYS.forEach((k) => {
    try { localStorage.removeItem(k); } catch (_e) { /* nur Komfort */ }
  });
  // Ein laufendes Neuzeichnen laedt noch mit der alten Sitzung: verwerfen,
  // und die naechste Sicht beginnt frisch (kein Austausch auf altem Inhalt).
  discardViewStage();
  drawnView = null;
  // Ein waehrend des Ladens vorgemerkter Lauf (Zeit-Tick, Poll) gehoert zur
  // alten Sitzung: nicht nachholen. Wer danach zeichnen soll (``boot`` nach
  // der Anmeldung), ruft ``render`` selbst.
  renderQueued = false;
  renderQueuedKeepScroll = true;
  const content = byId("content");
  if (content) clear(content);
  const modals = byId("modal-root");
  if (modals) clear(modals);
  // Die Kopfzeile und die Demo-Leiste liegen ausserhalb des Inhalts und leben
  // unter der Anmeldemaske weiter; ``boot`` baut sie nach der Anmeldung neu.
  const picker = byId("schema-picker");
  if (picker) clear(picker);
  renderUser();
  const banner = byId("demo-banner");
  if (banner) banner.remove();
  reserveDemoBannerSpace(null);
}

/**
 * Nimmt den angezeigten Vorgang aus der Ansicht, wenn der Kern ihn nicht
 * (mehr) herausgibt.
 *
 * Ein 404 bzw. 403 beim Nachladen heisst: Der Vorgang ist geloescht, oder die
 * aktuelle Anmeldung darf ihn nicht lesen. Dann darf der zuvor geladene Stand
 * nicht weiter angezeigt werden – sonst stuende ein fremder Vorgang samt Daten
 * auf dem Schirm, obwohl der Kern ihn verweigert.
 *
 * @param {*} err Fehlerobjekt aus ``request`` (``{status, detail}``) oder etwas anderes.
 * @returns {boolean} true, wenn der Vorgang verworfen und ein Hinweis gezeigt
 *   wurde; false bei jedem anderen Fehler (z. B. Verbindungsabbruch) – dann
 *   bleibt der Stand stehen, weil der Vorgang vermutlich noch existiert.
 */
function dropUnreadableInstance(err) {
  if (!isGoneError(err)) return false;
  forgetInstance();
  state.instanceId = null;
  state.instance = null;
  state.worklist = null;
  toast("info", "Vorgang nicht mehr verfügbar",
    ["Er wurde gelöscht, oder diese Anmeldung darf ihn nicht einsehen."]);
  return true;
}

/**
 * Vergisst die gemerkte Anmeldung samt Login-Bindung (Abmelden, Ablauf), solange
 * ``state.token`` noch gesetzt ist. Die eines anderen Tabs bleibt
 * (``savedSignInIsOwn``).
 */
function forgetSavedSignIn() {
  if (!savedSignInIsOwn()) return;
  ["authToken", SESSION_OWNER_KEY].forEach((k) => {
    try { localStorage.removeItem(k); } catch (_e) { /* nur Komfort */ }
  });
}

/**
 * Meldet ab: beendet die Sitzung am Server und sofort hier, dann die
 * Anmeldemaske.
 *
 * Alles Sitzungsbezogene wird verworfen (``resetSessionState``) -- die naechste
 * Person am selben Browser sieht nichts von dieser Sitzung. Auf die Antwort des
 * Servers wartet hier nichts: Kaeme sie spaet, raeumte sie sonst die Anmeldung
 * der naechsten Person ab. Ist schon abgemeldet, geschieht nichts (zweiter
 * Druck; die Eingaben in der Maske bleiben). Eine laufende Anmeldung der Demo
 * verfaellt (``latestDemoLogin``).
 *
 * Die Anfrage geht auch dann noch hinaus, wenn im selben Moment die Seite
 * verlassen wird (``keepalive`` in ``request``). Grenze: Ist der Server nicht
 * erreichbar, endet die Sitzung nur in diesem Browser; am Server laeuft sie bis
 * zu ihrem Ablauf. Nachgereicht wird nichts -- dafuer muesste der Browser das
 * Token behalten.
 *
 * @returns {Promise<void>} fertig, wenn die Maske steht (bzw. ohne
 *   Passwort-Anmeldung der neue Start durch ist).
 */
async function logout() {
  if (sessionPhase === "closed" && !state.token) return;
  latestDemoLogin += 1;
  cancelBootRetry();  // ein wartender Start gehoerte zu dieser Anmeldung
  state.startPending = false;
  // Die Anfrage traegt noch das Token; scheitert sie, gilt das Abmelden hier trotzdem.
  api.post("/auth/logout").catch(() => { /* hier ist schon abgemeldet */ });
  closeSession(false);
  forgetSavedSignIn();
  state.token = "";
  byId("auth-token").value = "";  // Token von Hand: auch im Feld nicht stehen lassen
  state.principal = null;
  clearToasts();  // nichts von dieser Sitzung bleibt fuer die naechste stehen
  resetSessionState();
  if (state.passwordLogin) showLoginOverlay();
  else await boot();
}

/** Hinweis der Anmeldemaske, nachdem der Kern die Sitzung beendet hat. */
const SESSION_EXPIRED_NOTICE = "Ihre Sitzung ist abgelaufen \u2013 bitte erneut anmelden. "
  + "Was nach dem Ablauf abgeschickt wurde, ist nicht gespeichert; Eingaben in einem "
  + "offenen Dialog sind verworfen.";

/**
 * Hinweis, den die naechste Anmeldemaske ueber dem Formular zeigt (oder ``""``).
 * Gesetzt von ``expireSession``, geleert nach einer erfolgreichen Anmeldung --
 * so traegt auch die Maske eines folgenden ``boot`` (Neuladen) den Grund.
 */
let loginNotice = "";

/**
 * Beendet die Sitzung im Client, nachdem der Kern sie beendet hat (401).
 *
 * Aufgerufen von ``request`` bei jeder 401 einer angemeldeten Sitzung
 * (``isSessionEnd``), nie fuer die Anmeldung selbst. Wirkt wie ein Abmelden
 * ohne Serveraufruf: alles Laufende beenden (``closeSession``), Token und
 * Login-Bindung verwerfen, alles Sitzungsbezogene leeren (``resetSessionState``: angezeigte Daten, offene
 * Dialoge, Tour), Meldungen der Sitzung entfernen, dann die Anmeldemaske mit
 * :data:`SESSION_EXPIRED_NOTICE` zeigen (bzw. im Firmen-Login-Modus dessen
 * Karte). Der Hinweis verspricht nichts, was der Client nicht halten kann:
 * Er sagt, dass Abgeschicktes nicht gespeichert und Dialog-Eingaben
 * verworfen sind -- eine 401 lehnt der Kern vor jeder Aenderung ab.
 *
 * Nur wo es eine Anmeldung gibt, zu der man zurueckkehren kann (Passwort-
 * Login, Firmen-Login). Im Token-Modus (Token von Hand in der Seitenleiste)
 * bleibt das Token stehen; der Fehler zeigt dort nur den deutschen Text.
 *
 * @returns {boolean} true, wenn die Sitzung beendet wurde; false, wenn es
 *   keine gab (kein Token -- auch der zweite von zwei gleichzeitigen 401)
 *   oder der Modus keine Anmeldemaske kennt.
 */
function expireSession() {
  const oidc = state.authMode === "jwt" && !!state.oidc;
  if (!state.token || !(state.passwordLogin || oidc)) return false;
  state.startPending = false;  // gewartet wurde auf diese Anmeldung
  closeSession(false);
  forgetSavedSignIn();
  state.token = "";
  state.principal = null;
  clearToasts();
  resetSessionState();
  renderUser();
  loginNotice = SESSION_EXPIRED_NOTICE;
  if (state.passwordLogin) showLoginOverlay();
  else showOidcLoginOverlay();
  return true;
}

// --- Public-demo login conveniences (demo mode only) ----------------------

// Log in as a seeded demo user by exchanging the advertised demo credentials
// for a session token (via the normal /auth/login path -- no auth bypass).
// Returns true on success. Used for the silent auto-login and role switching.
// Demo users skip the forced first-change, so no password-change step follows.
//
// Es gilt die zuletzt begonnene Anmeldung (``latestDemoLogin``): Antwortet der
// Server auf zwei schnelle Rollenwechsel in anderer Reihenfolge, verfaellt die
// fruehere, und der Rueckgabewert ist ``null`` -- der Aufrufer tut dann nichts.
/** Nummer der zuletzt begonnenen Anmeldung der Demo (``demoLoginAs``). */
let latestDemoLogin = 0;

async function demoLoginAs(login) {
  const mine = ++latestDemoLogin;
  let res;
  try { res = await api.post("/auth/login", { login, password: state.demoPassword }); }
  catch (_e) { return latestDemoLogin === mine ? false : null; }
  if (latestDemoLogin !== mine) return null;
  await adoptSession(res.token, login);
  return true;
}

// One-click role switch from the demo banner: re-authenticate as another seeded
// demo user and reboot the app so nav/permissions reflect the new role.
async function switchDemoRole(login) {
  if (login === (state.principal && state.principal.subject)) return;
  const ok = await demoLoginAs(login);
  if (ok === null) return;  // ein spaeterer Wechsel hat uebernommen
  if (ok) {
    // Wer die Leiste geschlossen hatte, sieht sie nach dem Wechsel nur
    // eingeklappt wieder -- als Hinweis auf die neue Rolle, nicht als volle
    // Leiste, die sich jedes Mal neu aufdraengt.
    if (sessionStorage.getItem("demoBannerDismissed") === "1") {
      storageSet(localStorage, DEMO_BANNER_COLLAPSED_KEY, "1");
    }
    sessionStorage.removeItem("demoBannerDismissed");
    hideOverlay();
    await boot();
  } else if (sessionOver()) {
    // Der Wechsel hatte eine Wiederanmeldung abgeloest: Es gilt keine Sitzung.
    expireSession();
  } else {
    toast("err", "Rollenwechsel fehlgeschlagen", ["Bitte erneut versuchen."]);
  }
}

// Mount (or refresh) the dismissible demo banner: shows the current demo
// identity and offers one-click switches to the other seeded roles plus the
// shared password. Idempotent -- re-created on each boot so it reflects the
// active role; stays hidden once dismissed for the session.
// Derive the demo's own trial id from its hostname (trial-<id>.fly.dev). Sent
// with the survey so the operator can match feedback to the earlier lead mail
// from the same session (both carry the id). Empty when not on a trial host.
function currentTrialId() {
  const m = /^trial-([0-9a-f]+)\./.exec(window.location.hostname);
  return m ? m[1] : "";
}

// A 1..5 radio scale as one row of options; read the pick with
// ``node.querySelector('input:checked')`` after submit.
function scaleField(name) {
  return el("div", { class: "survey-scale" },
    ...[1, 2, 3, 4, 5].map((i) =>
      el("label", { class: "survey-scale-opt" },
        el("input", { type: "radio", name, value: String(i) }),
        el("span", {}, String(i)))));
}

// The post-demo, 2-minute survey ("Demo beenden"). Purely a demo feature: it is
// only reachable when the server advertised a broker feedback URL. The answers
// are POSTed cross-origin to the broker (which relays them by e-mail and stores
// nothing); delivery is best-effort, so the visitor is always thanked, even if
// the POST fails. Nothing here touches the correctness core.
// sessionStorage key: set as soon as the survey has been shown once (by the
// "Demo beenden" button or by the exit-intent hook below), so a visitor is
// asked at most once per demo session and never nagged.
const SURVEY_OFFERED_KEY = "demoSurveyOffered";

function endDemoSurvey() {
  if (!state.demoFeedbackUrl) return;
  sessionStorage.setItem(SURVEY_OFFERED_KEY, "1");
  const roleSel = el("select", { class: "input" },
    el("option", { value: "" }, "– bitte wählen –"),
    ...["Fachbereich / Prozessverantwortung", "IT / Entwicklung", "Beratung / Consulting",
      "Management / Geschäftsführung", "Lehre / Studium", "Sonstiges"]
      .map((r) => el("option", { value: r }, r)));
  const intentSel = el("select", { class: "input" },
    el("option", { value: "" }, "– bitte wählen –"),
    ...["Ja, konkret", "Ja, perspektivisch", "Eher nicht", "Nein"]
      .map((v) => el("option", { value: v }, v)));
  const comment = el("textarea", { class: "input", rows: "3", maxlength: "2000",
    placeholder: "Was hat gefehlt, was war unklar, was würdest du verbessern?" });

  const field = (label, node) => el("label", { class: "survey-field" },
    el("span", { class: "survey-q" }, label), node);
  const body = el("div", { class: "survey" },
    field("Was beschreibt dich am besten?", roleSel),
    field("Wie zufrieden bist du mit ProcWorks insgesamt? (1 = gar nicht, 5 = sehr)",
      scaleField("satisfaction")),
    field("ProcWorks lässt per Konstruktion keine fehlerhaften Prozessmodelle zu. "
      + "Wie wichtig ist dir das? (1–5)", scaleField("cbc")),
    field("Wie leicht fiel dir das Modellieren? (1–5)", scaleField("ease")),
    field("Könntest du dir vorstellen, ProcWorks einzusetzen?", intentSel),
    field("Was würdest du verbessern? (optional)", comment));

  const scale = (name) => {
    const hit = body.querySelector(`input[name="${name}"]:checked`);
    return hit ? Number(hit.value) : null;
  };
  openModal("Demo beenden – 2-Minuten-Feedback", body, async () => {
    const payload = {
      trial_id: currentTrialId(),
      role: roleSel.value,
      satisfaction: scale("satisfaction"),
      cbc_importance: scale("cbc"),
      ease: scale("ease"),
      intent: intentSel.value,
      comment: comment.value,
    };
    try {
      await fetch(state.demoFeedbackUrl, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
    } catch (_e) { /* best-effort: thank the visitor regardless */ }
    toast("success", "Danke für dein Feedback!",
      ["Es hilft uns, ProcWorks zu verbessern. Du kannst den Tab jetzt schließen."]);
    return true;
  }, "Absenden & beenden");
}

// Minimum time on the page before the exit-intent survey may appear. A visitor
// who tabs away in the first minute has not seen enough to answer, and being
// asked immediately reads as nagging.
const SURVEY_MIN_DWELL_MS = 60000;

// Offer the survey when the visitor *leaves* the tab, not only when they use
// the "Demo beenden" button -- closing the window is otherwise the one exit
// that yields no feedback at all.
//
// Deliberately hooked to ``visibilitychange`` rather than ``beforeunload``:
// browsers forbid arbitrary UI (and any reliable async work) during unload, so
// a survey shown there would either be suppressed or lose the answers. Here the
// modal is opened while the tab is hidden and is simply *waiting* when the
// visitor comes back. Someone who never returns is unreachable either way --
// that case is a mail, which we deliberately do not send (contact data lives
// only for the duration of the lead request, never stored).
//
// Guarded so it fires at most once, only in the public demo (a feedback URL is
// configured), only after a real dwell time, and never on top of an open modal
// or a half-filled form (``userIsBusy``).
function installExitIntentSurvey() {
  if (!state.demoFeedbackUrl) return;
  if (sessionStorage.getItem(SURVEY_OFFERED_KEY) === "1") return;
  const armedAt = Date.now();
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "hidden") return;
    if (sessionStorage.getItem(SURVEY_OFFERED_KEY) === "1") return;
    if (Date.now() - armedAt < SURVEY_MIN_DWELL_MS) return;
    if (userIsBusy()) return;
    if (typeof Tour !== "undefined" && Tour.running) return;   // Tour laeuft
    endDemoSurvey();   // marks the session as offered
  });
}

/** localStorage-Schluessel: Demo-Banner eingeklappt (ueberlebt Neuladen). */
const DEMO_BANNER_COLLAPSED_KEY = "demoBannerCollapsed";

/**
 * Hinweis an Besucher der oeffentlichen Demo: dort nur mit fiktiven Daten arbeiten.
 *
 * Die Demo ist eine oeffentlich erreichbare Wegwerf-Instanz. Wer dort seine
 * tatsaechlichen Unternehmensprozesse nachbaut oder echte Personen eintraegt,
 * legt Betriebsinterna und personenbezogene Daten auf einem fremden Server ab.
 * Der Satz steht deshalb dort, wo eingegeben wird: in der ausgeklappten Leiste
 * und im Tooltip der eingeklappten. Eine Quelle fuer beide Stellen.
 */
const DEMO_PRIVACY_NOTE =
  "Nur fiktive Beispieldaten: Bitte keine personenbezogenen Daten und keine echten Unternehmensprozesse eingeben.";

/** Liest einen Speicherwert fehlertolerant (privater Modus -> null). */
function storageGet(store, key) {
  try { return store.getItem(key); } catch (e) { return null; }
}
/** Schreibt einen Speicherwert fehlertolerant (privater Modus -> ignoriert). */
function storageSet(store, key, value) {
  try { store.setItem(key, value); } catch (e) { /* nur Komfort */ }
}

/**
 * Reserviert unten Platz fuer den Demo-Banner, statt ihn ueber die App zu legen.
 *
 * Der Banner ist fest positioniert. Frueher lag er ueber allem -- auch ueber dem
 * unteren Teil der Schritt-Karte, ueber Dialogen und Toasts. Jetzt meldet er seine Hoehe als CSS-Variable `--demo-banner-h`;
 * `.app` wird um genau diese Hoehe kuerzer und die Toasts sitzen darueber.
 * Ein ResizeObserver haelt den Wert beim Umbrechen (schmales Fenster) aktuell.
 * @param {HTMLElement|null} banner der Banner oder null (entfernt)
 */
function reserveDemoBannerSpace(banner) {
  const root = document.documentElement;
  if (reserveDemoBannerSpace._obs) { reserveDemoBannerSpace._obs.disconnect(); reserveDemoBannerSpace._obs = null; }
  const apply = () => {
    const h = banner && banner.isConnected ? Math.ceil(banner.getBoundingClientRect().height) + 20 : 0;
    root.style.setProperty("--demo-banner-h", h + "px");
  };
  apply();
  if (banner && typeof ResizeObserver !== "undefined") {
    reserveDemoBannerSpace._obs = new ResizeObserver(apply);
    reserveDemoBannerSpace._obs.observe(banner);
  }
}

/**
 * Baut den Demo-Hinweis unten am Fenster neu auf (nur im oeffentlichen Demo-Modus).
 *
 * Drei Zustaende:
 * - fuer diese Sitzung geschlossen (sessionStorage `demoBannerDismissed`): nichts,
 * - eingeklappt (localStorage `demoBannerCollapsed`): ein kleiner Knopf; sein
 *   Tooltip und sein `aria-label` tragen `DEMO_PRIVACY_NOTE`,
 * - sonst die volle Leiste: angemeldete Person, Rollenwechsel, Passwort,
 *   `DEMO_PRIVACY_NOTE` als eigene Zeile (`.demo-privacy`) und die Knoepfe.
 * Ohne gespeicherten Zustand steht die Leiste ausgeklappt, der Hinweis ist
 * also beim ersten Besuch sichtbar.
 * Ein vorhandener Banner wird ersetzt; der Platz unten wird ueber
 * `reserveDemoBannerSpace` reserviert. Kein Rueckgabewert.
 */
function mountDemoBanner() {
  const old = byId("demo-banner");
  if (old) old.remove();
  if (sessionStorage.getItem("demoBannerDismissed") === "1") { reserveDemoBannerSpace(null); return; }

  // Eingeklappt: nur ein kleiner Knopf, der den Banner wieder oeffnet.
  if (storageGet(localStorage, DEMO_BANNER_COLLAPSED_KEY) === "1") {
    const pill = el("button", {
      id: "demo-banner", class: "demo-banner demo-banner-collapsed",
      title: `Demo-Hinweis mit Rollenwechsel und Passwort öffnen. ${DEMO_PRIVACY_NOTE}`,
      // Auch im Namen fuer Screenreader: ein Tooltip erreicht weder sie noch Touch-Geraete.
      "aria-label": `Demo-Hinweis öffnen. ${DEMO_PRIVACY_NOTE}`,
      onClick: () => { storageSet(localStorage, DEMO_BANNER_COLLAPSED_KEY, "0"); mountDemoBanner(); },
    }, el("span", { class: "demo-badge" }, "DEMO"), " Rollen & Passwort \u25B4");
    document.body.appendChild(pill);
    reserveDemoBannerSpace(pill);
    return;
  }

  const meLogin = state.principal && state.principal.subject;
  const meName = (state.principal && state.principal.display_name) || meLogin || "–";
  const meRole = ((state.principal && state.principal.roles) || [])
    .map((r) => ROLE_LABELS[r] || r).join(", ") || "ohne Rolle";

  const others = state.demoLogins.filter((u) => u.login !== meLogin);
  const caption = (u) => `${ROLE_LABELS[u.role] || u.role}: ${u.name}`;
  // Auf dem Handy eine Auswahlliste statt eines Knopfs je Rolle: Die
  // 13 Knoepfe brachen auf 390 px in viele Zeilen um, die Leiste wurde so hoch,
  // dass die App (sie macht der Leiste Platz, --demo-banner-h) kaum noch Raum
  // hatte -- und die Tour ihre Blase oben ueber den Menueknopf legen musste.
  const narrow = typeof window !== "undefined" && window.innerWidth <= 720;
  const switches = narrow && others.length
    ? [el("select", {
        class: "demo-switch-select", "aria-label": "Andere Rolle testen",
        onChange: (e) => { if (e.target.value) switchDemoRole(e.target.value); },
      },
        el("option", { value: "" }, "Andere Rolle testen \u2026"),
        ...others.map((u) => el("option", { value: u.login }, caption(u))))]
    : others.map((u) => el("button", {
        class: "demo-switch",
        title: `Als ${u.name} anmelden`,
        onClick: () => switchDemoRole(u.login),
      }, caption(u)));

  const banner = el("div", { id: "demo-banner", class: "demo-banner", role: "region", "aria-label": "Demo-Hinweis" },
    el("div", { class: "demo-banner-main" },
      el("span", { class: "demo-badge" }, "DEMO"),
      el("span", {}, `Angemeldet als ${meName} (${meRole}).`),
      switches.length
        ? el("span", { class: "demo-switch-wrap" },
            narrow ? null : el("span", { class: "demo-switch-label" }, "Andere Rolle testen:"),
            ...switches)
        : null,
      state.demoPassword
        ? el("span", { class: "demo-pw" }, `Passwort: ${state.demoPassword}`)
        : null,
      el("span", { class: "demo-privacy" }, DEMO_PRIVACY_NOTE)),
    el("div", { class: "demo-banner-actions" },
      state.demoFeedbackUrl
        ? el("button", {
            class: "demo-end", title: "Demo beenden und kurz Feedback geben",
            onClick: endDemoSurvey,
          }, "Demo beenden")
        : null,
      el("button", {
        class: "demo-banner-close", "aria-label": "Hinweis einklappen", title: "Einklappen",
        onClick: () => { storageSet(localStorage, DEMO_BANNER_COLLAPSED_KEY, "1"); mountDemoBanner(); },
      }, "\u25BE"),
      el("button", {
        class: "demo-banner-close", "aria-label": "Hinweis schließen", title: "Für diese Sitzung schließen",
        onClick: () => { sessionStorage.setItem("demoBannerDismissed", "1"); banner.remove(); reserveDemoBannerSpace(null); },
      }, "×")));

  document.body.appendChild(banner);
  reserveDemoBannerSpace(banner);
}

/**
 * Zeigt in Kopfzeile und Fuss, wer angemeldet ist, und „Abmelden“ dazu.
 *
 * Steht die Person noch nicht fest, behauptet beides nichts -- weder „offen“ noch
 * einen Namen noch „nicht angemeldet“. „Abmelden“ gibt es im Passwort-Betrieb und
 * auf dem Warteschirm fuer jede Anmeldung mit Token: Es ist dort der einzige Weg
 * zu jemand anderem.
 */
function renderUser() {
  const pill = byId("user-pill");
  const foot = byId("auth-user");
  const logoutBtn = byId("logout-btn");
  const p = state.principal;
  const bound = p && p.agent_id;
  const roles = (p && p.roles) || [];
  const roleText = roles.map((r) => ROLE_LABELS[r] || r).join(", ");
  const showLogout = p ? state.passwordLogin : state.startPending && !!state.token;
  if (logoutBtn) logoutBtn.style.display = showLogout ? "" : "none";
  if (!p && state.startPending) {
    // Start im Ausfall: Die Anmeldung ist noch nicht geprueft -- weder
    // „offen“ noch „nicht angemeldet“ behaupten.
    pill.textContent = "nicht gepr\u00FCft";
    pill.className = "pill pill-gray";
    foot.textContent = state.connected === false
      ? "Server nicht erreichbar \u2013 die Anmeldung wird gepr\u00FCft, sobald er antwortet."
      : findingText({ code: "AUTH.sign-in-unconfirmed", params: {} });
    return;
  }
  if (awaitsPerson()) {
    // Die Antwort kommt gleich; dauert sie laenger: ``announceSlowConfirmation``.
    pill.textContent = "wird gepr\u00FCft";
    pill.className = "pill pill-gray";
    foot.textContent = "Anmeldung wird gepr\u00FCft \u2026";
    return;
  }
  if (!p) {
    pill.textContent = "nicht angemeldet";
    pill.className = "pill pill-gray";
    foot.textContent = "Nicht angemeldet";
    return;
  }
  // Open dev mode: anonymous principal with all roles -> show "offen".
  const open = !bound && roles.length >= 4;
  pill.textContent = open ? "offen" : (p.display_name || p.subject);
  pill.className = "pill " + (open ? "pill-gray" : "pill-green");
  if (showLogout) {
    clear(foot);
    foot.appendChild(el("span", {}, `${p.display_name || p.subject} \u00B7 ${roleText || "ohne Rolle"}`));
    foot.appendChild(document.createTextNode(" \u00B7 "));
    foot.appendChild(el("a", {
      href: "#", onClick: (e) => { e.preventDefault(); showChangePasswordOverlay(false); },
    }, "Passwort \u00E4ndern"));
    return;
  }
  foot.textContent = open
    ? "Modus: offen (kein Login)"
    : `${p.display_name || p.subject} \u00B7 ${roleText || "ohne Rolle"}`;
}

// Hide nav entries the current role may not use and keep the active view valid.
function applyRoleNav() {
  const buttons = [...byId("nav").children];
  buttons.forEach((b) => {
    const allowed = VIEW_ROLES[b.dataset.view] || [];
    const visible = hasRole(...allowed);
    b.style.display = visible ? "" : "none";
  });
  const allowedNow = hasRole(...(VIEW_ROLES[state.view] || []));
  if (!allowedNow) {
    // Die Startsicht der Rolle (Bearbeiter: „Meine Aufgaben“); ohne Rolle mit
    // einer Sicht der erste sichtbare Menueeintrag wie bisher.
    const start = startViewOfRole();
    const first = buttons.find((b) => b.style.display !== "none");
    const next = start || (first && first.dataset.view);
    if (next) {
      state.view = next;
      // Berichtigung, kein Schritt der Person: die Adresse ersetzen.
      routeReplaceNext = true;
    }
  }
}

async function setToken(token) {
  await adoptSession(token.trim());
  await boot();
}

// Laeuft gerade eine Sichtfunktion? Und wurde waehrenddessen erneut gerendert?
// Siehe render() -- diese beiden Merker verhindern das Ueberlappen zweier
// Renderlaeufe.
let renderBusy = false;
/**
 * Die Sicht, die ``render`` zuletzt fertig gezeichnet hat (``null`` nach dem
 * Abmelden). Nur wenn sie mit der zu zeichnenden uebereinstimmt, bleibt der
 * alte Inhalt bis zum Austausch stehen (``openViewStage`` in core.js).
 * @type {string|null}
 */
let drawnView = null;
let renderQueued = false;
// Nur wenn ALLE vorgemerkten Laeufe die Rollposition behalten wollen
// (Live-Aktualisierung), behaelt sie auch der nachgeholte Lauf.
let renderQueuedKeepScroll = true;

/**
 * Hat die Person im Inhaltsbereich etwas eingegeben, das noch nicht
 * abgeschickt ist? Gesetzt von ``markContentDirty`` (input/change an einem
 * Formularfeld in ``#content``), geloescht bei jedem Neuzeichnen der Sicht –
 * danach steht ohnehin ein frisches Formular da. Solange es gesetzt ist,
 * zeichnet die automatische Aktualisierung nicht neu (``userIsBusy``); sie
 * bietet stattdessen „Aktualisieren“ an (``showLiveRefreshHint``).
 */
let contentDirty = false;

/**
 * Zeichnet die aktuelle Sicht neu.
 *
 * @param {{keepScroll?: boolean}} [opts] ``keepScroll: true`` (automatische
 *   Aktualisierung): Rollposition des Inhalts danach wiederherstellen.
 *   Ohne Option (Aktion der Person, Sichtwechsel) beginnt die Sicht oben.
 *
 * **Renderlaeufe ueberlappen sich nie.** Die Sichtfunktionen sind asynchron und
 * folgen alle demselben Muster: erst ``clear(content)``, dann ``await api.get``,
 * dann anhaengen. Starten zwei Laeufe kurz nacheinander, leert der zweite den
 * Inhalt, waehrend der erste noch auf die API wartet -- und danach haengen
 * *beide* ihre Panels an. Sichtbar wurde das als **doppelte Bereiche** in „Meine
 * Aufgaben" (zweimal „Offene Aufgaben", zweimal „Abwesenheit").
 *
 * Ausloeser gibt es auf den Laufzeit-Sichten reichlich, und sie treffen sich
 * genau beim Erledigen einer Aufgabe: der Klick-Callback, der Revisions-Poll
 * (das Erledigen erhoeht die Revision), der Zeit-Tick und -- waehrend des
 * Tutorials -- der Tour-Tick, der den Schritt weiterschaltet. Deshalb fiel es im
 * Tutorial auf; der Fehler ist aber nicht tutorial-spezifisch.
 *
 * Statt jede Sicht einzeln abzusichern, werden die Laeufe hier **zusammen-
 * gefasst**: waehrend einer laeuft, wird ein weiterer nur vorgemerkt und danach
 * genau einmal nachgeholt. Der zuletzt gewuenschte Zustand wird also immer
 * gezeichnet, nur eben nacheinander statt verschraenkt.
 *
 * **Ein Fehler haelt die Oberflaeche nie an.** Wirft die Sicht oder der Rahmen
 * um sie herum (Kopfzeile, Menue) -- sofort oder spaeter --, steht der Grund in
 * der Sicht (``showViewFailure``), die Sperre faellt, und die naechste Sicht
 * zeichnet. ``render`` selbst wirft nie.
 *
 * Zwischen zwei Anmeldungen (``sessionOver``) zeichnet nichts: Hinter der
 * Anmeldemaske bleibt der Inhalt leer, wer immer noch zu Ende laeuft. Ebenso,
 * solange der Start auf den Server wartet (``showStartPending``) oder die Person
 * noch nicht feststeht -- wie ``navigateTo`` bei einem Klick ins Menue.
 */
function render(opts) {
  if (sessionOver() || state.startPending || awaitsPerson()
      || (state.passwordLogin && !state.principal)) return;
  const keepScroll = !!(opts && opts.keepScroll);
  if (state.view !== drawnView) forgetContentPress();
  if (renderBusy) {
    renderQueued = true;
    renderQueuedKeepScroll = renderQueuedKeepScroll && keepScroll;
    return;
  }
  renderBusy = true;
  // Guard against a stale/unknown persisted view (e.g. after a rename) so the
  // dispatch never dereferences an undefined entry.
  if (!VIEW_META[state.view]) { state.view = "model"; routeReplaceNext = true; }
  let drawing;
  try { drawing = drawCurrentView(keepScroll); }
  catch (err) { showViewFailure(err); drawing = Promise.resolve(); }
  drawing
    .catch(() => { /* Nacharbeit (Tour): die Sicht steht, weiter geht es trotzdem */ })
    // ``finally``, damit ein Fehler das Rendern nicht dauerhaft blockiert
    // (renderBusy bliebe sonst true). Erst hier ist die Sicht fertig
    // aufgebaut; ein waehrenddessen vorgemerkter Lauf wird jetzt nachgeholt.
    .finally(() => {
      renderBusy = false;
      if (renderQueued) {
        const keep = renderQueuedKeepScroll;
        renderQueued = false;
        renderQueuedKeepScroll = true;
        render({ keepScroll: keep });
      }
    });
}

/**
 * Zeichnet Rahmen und Inhalt der aktuellen Sicht (nur von ``render``
 * aufgerufen, das Ueberlappung und Fehler regelt).
 *
 * @param {boolean} keepScroll Rollposition des Inhalts danach wiederherstellen
 * @returns {Promise<void>} fertig, wenn die Sicht steht. Ein Fehler der
 *   Sichtfunktion ist dann schon in der Sicht gemeldet.
 * @throws {*} ein Fehler, bevor die Sichtfunktion anlief (Rahmen)
 */
function drawCurrentView(keepScroll) {
  // Neu gezeichnet = frisches Formular: nichts Ungespeichertes mehr auf dem Schirm.
  contentDirty = false;
  // Live-Aktualisierung: an derselben Stelle bleiben, statt nach oben zu springen.
  const scroller = keepScroll ? document.querySelector(".main") : null;
  const scrollTop = scroller ? scroller.scrollTop : 0;
  // Der Kontrollfluss-Vollbildmodus lebt nur in der Modellieren-Sicht; beim
  // Verlassen zuruecksetzen, damit er nicht als Overlay in anderen Sichten haengt.
  if (state.view !== "model") state.graphMaximized = false;
  // Remember the active view so a page reload restores it instead of always
  // falling back to "Modellieren".
  localStorage.setItem("view", state.view);
  // Die Sicht steht als Route in der Adresse (Zurueck/Vor, Lesezeichen).
  syncRoute();
  const meta = VIEW_META[state.view];
  byId("view-title").textContent = meta.title;
  byId("view-sub").textContent = meta.sub;
  byId("view-sub").title = meta.sub;   // gekuerzt angezeigt, voll im Tooltip
  renderSchemaPicker();
  setActiveNav();
  renderTourBadge();
  // Laufzeit-Sichten: Fokus und aufgeklappte Bereiche ueberstehen das
  // Neuzeichnen (captureViewState/restoreViewState in core.js). Nur, wenn die
  // Sicht dieselbe bleibt -- ein Sichtwechsel beginnt frisch.
  const content = byId("content");
  const viewBefore = state.view;
  // Steht dieselbe Laufzeit-Sicht schon da, zeichnet sie in einen
  // Zwischenbehaelter, und der alte Inhalt bleibt bedienbar, bis der neue
  // fertig geladen ist (beginViewContent/commitViewStage in core.js). Den
  // Ansichtszustand dann erst unmittelbar vor dem Austausch merken -- die
  // Person kann sich waehrend des Ladens weiterbewegt haben.
  // Sichtwechsel: nie der alte Inhalt unter dem neuen Titel, auch wenn die neue
  // Sicht scheitert, bevor sie ihn selbst leert.
  if (drawnView !== state.view) clear(content);
  const staged = keepsViewState() && drawnView === state.view && !!content.firstChild;
  let snapshot = keepsViewState() ? captureViewState(content) : null;
  // Auch die erste Zeichnung einer Laufzeit-Sicht (Sichtwechsel) laeuft ueber
  // den Zwischenbehaelter, nur auf leerem Inhalt -- nie der alte Inhalt unter
  // neuem Titel. So kann ``resetSessionState`` (Abmelden waehrend des Ladens)
  // auch sie verwerfen; vorher schrieb die Sicht direkt in ``#content``, und
  // die Daten der beendeten Sitzung erschienen nach dem Abmelden.
  const firstDraw = keepsViewState() && !staged;
  if (firstDraw) clear(content);
  if (staged || firstDraw) openViewStage(content);
  // Eine sofort geworfene Ausnahme endet wie eine spaetere: in der Sicht.
  let drawing;
  try { drawing = Promise.resolve(meta.fn()); }
  catch (err) { drawing = Promise.reject(err); }
  return drawing
    .catch((err) => { showViewFailure(err); })
    // Nicht zwischen Druecken und Loslassen austauschen: Der Klick ginge
    // verloren (``trackContentPress``). Bis dahin steht der alte Inhalt.
    .then(() => (staged ? contentPressEnded() : null))
    .then(() => {
      if (firstDraw) { commitViewStage(); return; }
      if (!staged) return;
      if (state.view === viewBefore && viewStagePending()) snapshot = captureViewState(content);
      commitViewStage();
    })
    .then(() => { drawnView = viewBefore; })
    // Waehrend eines Serverausfalls sagt jede Sicht oben, dass sie nicht
    // nachladen konnte -- auch eine mit zwischengespeicherten Daten.
    .then(() => { if (state.connected === false) showOutageBanner(); })
    .then(() => { if (scroller) scroller.scrollTop = scrollTop; })
    .then(() => { if (snapshot && state.view === viewBefore) restoreViewState(snapshot, content); })
    // Die Sichten bauen ihr DOM bei jedem Rendern komplett neu auf -- der Anker
    // der laufenden Tour existiert danach nicht mehr und muss neu gesucht
    // werden. Gekapselt, damit ein Fehler in der Tour nie die Sicht mitreisst.
    .then(() => { if (typeof Tour !== "undefined") Tour.afterRender(); })
    // Nie einen Zwischenbehaelter offen lassen (er finge sonst das naechste
    // Zeichnen einer anderen Sicht ab); ohne offenen ein No-op.
    .finally(() => {
      if (staged || firstDraw) commitViewStage();
      // Waehrend des Zeichnens abgemeldet: Die uebrigen Sichten schreiben direkt
      // in den Inhalt -- hinter der Anmeldemaske bleibt nichts davon stehen.
      if (sessionPhase === "closed") clear(content);
    });
}

/**
 * Meldet einen Fehler der gerade gezeichneten Sicht in dieser Sicht.
 *
 * - Ablehnung oder Ausfall (``request``): der Grund aus dem Meldungskatalog
 *   ueber dem, was die Sicht schon gezeichnet hat.
 * - Jeder andere Fehler (Ausnahme im Client): Die Sicht ist unvollstaendig und
 *   wird ganz durch die Meldung ersetzt -- was passiert ist, was weiter geht,
 *   ein Knopf zum erneuten Zeichnen und die technische Angabe fuer die
 *   Administration (sie steht auch in der Konsole).
 *
 * Nach dem Ende der Sitzung erscheint nichts: Die Anmeldemaske nennt den Grund
 * (``noticeShown``), und die Sicht bleibt leer.
 *
 * @param {*} err der gefangene Fehler
 */
function showViewFailure(err) {
  if (err && (err.noticeShown || err.sessionExpired)) return;
  // Ein offener Zwischenbehaelter kommt gleich auf den Schirm (``render``);
  // ein nicht genutzter wird dafuer verbraucht.
  const target = viewStage ? (viewStage.used = true, viewStage.node) : byId("content");
  const refused = err && (err.detail || err.status);
  if (refused) {
    target.insertBefore(el("div", { class: "view-failure", role: "alert" },
      loadErrorState(err, "Diese Ansicht konnte nicht vollst\u00E4ndig geladen werden")), target.firstChild);
    return;
  }
  console.error(err);
  clear(target);
  target.appendChild(el("div", { class: "panel view-failure", role: "alert" },
    el("div", { class: "panel-b" },
      el("p", null, findingText({ code: "UI.view-failed", params: {} }, { withHint: true })),
      el("button", { class: "btn small", type: "button", onClick: () => render() }, "Erneut anzeigen"),
      el("p", { class: "muted", style: "font-size:12px" },
        `Technische Angabe: ${state.view} \u2013 ${(err && err.message) || String(err)}`))));
}

/**
 * Setzt das Ausfall-Banner (``outageBanner``) an den Anfang des Inhalts.
 *
 * Einmal je Zeichnen: Die Sichten leeren ``#content`` selbst, ein Banner aus
 * einem frueheren Lauf steht also nie doppelt. Ohne Inhaltsbereich (frueher
 * Start) geschieht nichts.
 */
function showOutageBanner() {
  const content = byId("content");
  if (!content || content.querySelector(".outage-banner")) return;
  content.insertBefore(outageBanner(), content.firstChild);
}

/**
 * Zeigt in der Topbar das Abzeichen „Tutorial – es wird nichts gespeichert",
 * solange die Tour im schreibfreien Sandkasten laeuft.
 *
 * Ehrlichkeit gegenueber dem Nutzer: Er arbeitet dort auf einem Beispielprozess
 * und mit abgespielten Antworten -- das muss sichtbar sein, nicht versteckt.
 */
function renderTourBadge() {
  const slot = byId("tour-badge-slot");
  if (!slot) return;
  clear(slot);
  if (typeof Tour === "undefined" || !Tour.sandboxed) return;
  slot.appendChild(el("span", {
    class: "tour-badge",
    title: "Im Tutorial verl\u00E4sst kein schreibender Aufruf den Browser.",
  }, "Tutorial – es wird nichts gespeichert"));
}

// --------------------------------------------------------------------------
// Live-Aktualisierung (Auto-Refresh der Laufzeit-Sichten)
// --------------------------------------------------------------------------

// Views that mirror runtime progress and should refresh automatically when an
// activity/instance advances anywhere (e.g. another user completes a task).
// Modelling views are intentionally excluded so editing is never interrupted.
const LIVE_VIEWS = new Set(["run", "tasks", "testrun", "monitor"]);
const LIVE_POLL_MS = 4000;
let livePollBusy = false;

// True while the user is actively interacting (a modal/login overlay is open,
// the focus sits in a form field of the content area, or something was typed
// there and not yet sent -- contentDirty, regardless of focus). Auto-refresh is
// skipped then so it never wipes an open dropdown or a half-filled form.
function userIsBusy() {
  if (byId("modal-root").children.length) return true;
  const overlay = byId("auth-overlay");
  if (overlay && overlay.style.display !== "none") return true;
  if (contentDirty) return true;
  const active = document.activeElement;
  if (active && /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName)) {
    const content = byId("content");
    if (content && content.contains(active)) return true;
  }
  return false;
}

/**
 * Merkt eine Eingabe im Inhaltsbereich als „noch nicht abgeschickt“.
 *
 * Haengt (in ``wireNav``) als input-/change-Lauscher am Dokument. Zaehlt nur
 * Formularfelder in ``#content``; Felder mit ``data-live-safe`` sind
 * ausgenommen – ihr Wert liegt in ``state`` und uebersteht ein Neuzeichnen
 * (Simulation). Ohne diese Marke verwarf die automatische Aktualisierung
 * halb ausgefuellte Formulare, sobald der Fokus das Feld verliess.
 *
 * @param {Event} e das Ereignis
 */
function markContentDirty(e) {
  const t = e && e.target;
  if (!t || !/^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName)) return;
  if (t.hasAttribute && t.hasAttribute("data-live-safe")) return;
  const content = byId("content");
  if (content && content.contains(t)) contentDirty = true;
}

/**
 * Zeigt oben in der Sicht „Neue Daten – Aktualisieren“, statt die Sicht mit
 * ungespeicherten Eingaben neu zu zeichnen. Einmal je Sicht (kein Stapeln).
 * Der Knopf zeichnet neu – bewusst durch die Person, denn dabei gehen die
 * Eingaben verloren (Tooltip sagt das).
 */
function showLiveRefreshHint() {
  const content = byId("content");
  if (!content || content.querySelector(".live-refresh-hint")) return;
  const hint = el("div", { class: "live-refresh-hint", role: "status" },
    el("span", null, "Neue Daten sind da."),
    el("button", { class: "btn small", type: "button",
      title: "Zeichnet die Ansicht neu \u2013 nicht abgeschickte Eingaben gehen dabei verloren.",
      onClick: async () => {
        if (state.view === "run" && state.instanceId) {
          try { await loadInstance(state.instanceId); } catch (e) { dropUnreadableInstance(e); }
        }
        render({ keepScroll: true });
      } }, "Aktualisieren"));
  content.insertBefore(hint, content.firstChild);
}

// Poll the cheap runtime-event revision; when it changed, refresh the current
// live view so task lists and monitoring follow progress without a manual
// reload. The "run" view caches the loaded instance, so reload it first.
async function pollLiveUpdates() {
  if (livePollBusy) return;
  if (state.passwordLogin && !state.principal) return;
  livePollBusy = true;
  try {
    const res = await api.get("/monitoring/revision");
    const rev = res && typeof res.revision === "number" ? res.revision : 0;
    // Nach einem Ausfall einmal neu zeichnen, auch ohne neue Revision: Die
    // Sicht wurde waehrend des Ausfalls mit Fehlerzustand gezeichnet. Die
    // Marke bleibt stehen, bis wirklich neu gezeichnet wurde (eine gerade
    // beschaeftigte Person verschiebt das nur).
    const recovered = outageRedrawPending;
    if (rev === state.revision && !recovered) return;
    if (!LIVE_VIEWS.has(state.view)) {
      state.revision = rev;
      // Modellier- und Verwaltungssichten zeichnen nie von selbst neu; nur
      // der Hinweis auf den Ausfall verschwindet.
      outageRedrawPending = false;
      const content = byId("content");
      const banner = content && content.querySelector(".outage-banner");
      if (banner) banner.remove();
      return;
    }
    if (userIsBusy()) {
      // Ungespeicherte Eingaben (nicht Dialog/Anmeldung): Daten nicht still
      // verschlucken, sondern Neuladen anbieten.
      if (contentDirty && !byId("modal-root").children.length) showLiveRefreshHint();
      // Die Revision bewusst NICHT uebernehmen: Sie gilt erst als gesehen,
      // wenn neu gezeichnet wurde. Sonst verfiel eine waehrend eines Dialogs
      // eingetroffene Aenderung bis zum naechsten Zeit-Tick (bis zu 30 s).
      return;
    }
    state.revision = rev;
    // Vor dem Nachladen zuruecksetzen: scheitert es erneut am Ausfall, merkt
    // ``setConnected(false)`` ihn wieder vor.
    outageRedrawPending = false;
    if (state.view === "run" && state.instanceId) {
      // 404/403: geloescht oder nicht (mehr) lesbar -> aus der Ansicht nehmen,
      // nie den alten Stand stehen lassen. Andere Fehler (Netz) behalten ihn.
      try { await loadInstance(state.instanceId); } catch (e) { dropUnreadableInstance(e); }
    }
    render({ keepScroll: true });
  } catch (_e) {
    // Silent: a transient API hiccup must not spam toasts on a background poll.
  } finally {
    livePollBusy = false;
  }
}

/**
 * Laedt die Laufzeit-Sicht sofort nach, wenn der Kern eine Aktion mit 409
 * abgelehnt hat.
 *
 * Ein 409 heisst: Der Stand, auf dem die Person handelte, ist ueberholt (meist
 * hat jemand anderes den Schritt schon erledigt oder uebernommen). Die Meldung
 * raet zum Aktualisieren -- die Liste zeigte den erledigten Schritt aber bis
 * zum naechsten Poll bzw. Zeit-Tick weiter. Jetzt zeichnet sie sofort neu,
 * auch hinter einem offenen Dialog (der bleibt stehen; beim Schliessen ist
 * die Liste schon aktuell). Nur Anzeige: Was erlaubt ist, entscheidet der Kern.
 *
 * @param {*} err der gefangene Fehler von ``request``.
 * @returns {Promise<void>|undefined} das Nachladen, oder ``undefined``, wenn
 *   nichts zu tun ist: kein 409, keine Laufzeit-Sicht. Stehen im Inhalt nicht
 *   abgeschickte Eingaben (``contentDirty``), wird nicht ueber sie hinweg
 *   gezeichnet, sondern „Aktualisieren“ angeboten (``showLiveRefreshHint``).
 */
function refreshAfterConflict(err) {
  if (!err || err.status !== 409 || !LIVE_VIEWS.has(state.view)) return undefined;
  if (contentDirty) { showLiveRefreshHint(); return undefined; }
  const reload = state.view === "run" && state.instanceId
    ? loadInstance(state.instanceId).catch((e) => dropUnreadableInstance(e))
    : Promise.resolve();
  return reload.then(() => render({ keepScroll: true }));
}

// Views whose time-based worklist criticality "walks on" as wall-clock time
// passes, even without a new runtime event (Zeitbasierte-Priorisierung 7).
const TIME_TICK_VIEWS = new Set(["tasks", "testrun", "monitor", "run"]);
const TIME_TICK_MS = 30000;

// Re-render the current time-sensitive view on a slow cadence so the "Fällig"
// countdown and the criticality bands advance without a triggering event. Kept
// separate from the (event-driven) revision poll and skipped while the user is
// busy, so it never disturbs an open form or modal.
function tickTimeViews() {
  if (!TIME_TICK_VIEWS.has(state.view) || userIsBusy()) return;
  if (state.passwordLogin && !state.principal) return;
  render({ keepScroll: true });
}

// Start the background poll exactly once (boot may run repeatedly on re-login).
function startLiveUpdates() {
  if (startLiveUpdates._started) return;
  startLiveUpdates._started = true;
  setInterval(pollLiveUpdates, LIVE_POLL_MS);
  setInterval(tickTimeViews, TIME_TICK_MS);
}

/**
 * Haelt die App hinter einem Dialog oder der Anmeldemaske ``inert``.
 *
 * ``inert`` nimmt die Seite aus der Tab-Reihenfolge und fuer Klicks aus dem
 * Spiel. Ohne das sprang Tab aus der Anmeldemaske in die verdeckte App und
 * lief bei offenem Dialog durch die Liste dahinter. Ein Beobachter statt
 * Aufrufen in openModal/showOverlay: Dialoge werden an mehreren Stellen
 * geschlossen (Abbrechen, Hintergrund, Bestaetigen, Escape), und die Sperre
 * darf nie haengen bleiben.
 */
function watchInert() {
  const modalRoot = byId("modal-root");
  const overlay = byId("auth-overlay");
  if (!modalRoot || !overlay || typeof MutationObserver === "undefined") return;
  const obs = new MutationObserver(syncInert);
  obs.observe(modalRoot, { childList: true });
  obs.observe(overlay, { childList: true, attributes: true, attributeFilter: ["style"] });
  syncInert();
}

/** Setzt ``inert`` auf der App genau dann, wenn Dialog oder Anmeldemaske offen sind. */
function syncInert() {
  const app = document.querySelector(".app");
  const modalRoot = byId("modal-root");
  const overlay = byId("auth-overlay");
  if (!app || !modalRoot || !overlay) return;
  const blocked = modalRoot.childElementCount > 0 || overlay.style.display !== "none";
  if (blocked) app.setAttribute("inert", ""); else app.removeAttribute("inert");
}

function wireNav() {
  // Ungespeicherte Eingaben im Inhalt erkennen (schuetzt sie vor der
  // automatischen Aktualisierung, siehe markContentDirty).
  document.addEventListener("input", markContentDirty, true);
  document.addEventListener("change", markContentDirty, true);
  // Letztes Fokusziel im Inhalt merken: Faellt der Fokus beim Neuzeichnen auf
  // <body>, findet render sein Gegenstueck wieder (captureViewState).
  document.addEventListener("focusin", trackContentFocus, true);
  // Ein Druck im Inhalt haelt den Austausch auf, bis der Klick da ist.
  ["pointerdown", "pointerup", "pointercancel", "keydown", "keyup"].forEach((type) =>
    document.addEventListener(type, trackContentPress, true));
  const skip = byId("skip-link");
  if (skip) skip.addEventListener("click", skipToContent);
  // Zurueck/Vor und eine von Hand geaenderte Adresse wechseln die Sicht.
  window.addEventListener("popstate", onRouteChange);
  window.addEventListener("hashchange", onRouteChange);
  byId("nav").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-view]");
    if (!btn) return;
    state.view = btn.dataset.view;
    // A direct nav click is a fresh intent -- drop any badge-driven highlight
    // and the control-flow return point (it would otherwise be stale).
    state.dataFocusNode = null;
    state.staffFocusNode = null;
    state.orgFocusUnit = null;
    state.orgFocusAgents = [];
    state.returnTo = null;
    // Auf dem Smartphone faehrt die Menue-Schublade nach der Wahl wieder ein,
    // damit sofort der gewaehlte Inhalt (z. B. „Meine Aufgaben") sichtbar ist.
    closeMobileNav();
    render();
  });
  const sideToggle = byId("sidebar-toggle");
  if (sideToggle) sideToggle.addEventListener("click", toggleSidebar);
  // Mobile Menue-Schublade: Hamburger oeffnet/schliesst, Tipp auf den
  // abdunkelnden Hintergrund schliesst.
  const burger = byId("nav-burger");
  if (burger) burger.addEventListener("click", toggleMobileNav);
  const scrim = byId("nav-scrim");
  if (scrim) scrim.addEventListener("click", closeMobileNav);
  // Escape verlaesst das Kontrollfluss-Vollbild, hebt die Auswahl im
  // Kontrollfluss auf (beide Oberflaechen) bzw. schliesst die mobile Menue-Schublade (in dieser
  // Reihenfolge, jeweils nur wenn aktiv). Eingaben in einem Feld bleiben
  // unberuehrt -- sonst raeumte Escape mitten im Tippen die Karte weg.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    // Auch aus einem Feld und wenn der Fokus neben der Karte liegt: Escape
    // verlaesst sie, wenn sie einen Ausweg hat -- sonst geschieht nichts.
    if (overlayOpen()) {
      if (overlayCancel && !e.isComposing) { e.preventDefault(); overlayCancel(); }
      return;
    }
    if (isTypingTarget()) return;
    // Steht ein Dialog offen, gehoert die Taste ihm -- die Sicht dahinter
    // duerfte sonst umbauen, waehrend der Dialog noch auf ihr arbeitet.
    const modal = byId("modal-root");
    if (modal && modal.childElementCount) return;
    if (state.graphMaximized) {
      state.graphMaximized = false;
      render();
    } else if (state.view === "model" && state.selectedNode) {
      state.selectedNode = null;
      render();
    } else if (document.documentElement.getAttribute("data-mobile-nav") === "open") {
      closeMobileNav();
    }
  });
  // Tastaturnavigation im Kontrollfluss (Stufe U4): Pfeiltasten
  // bewegen die Auswahl entlang des Spine bzw. zwischen den Zweigen, Enter holt
  // den Fokus in die Schritt-Karte. Gilt in beiden Modellier-Oberflaechen --
  // beide fuehren dieselbe Auswahl (state.selectedNode) und ruecken den
  // gewaehlten Knoten ins Bild.
  document.addEventListener("keydown", (e) => {
    const dir = ARROW_DIRS[e.key];
    if (!dir && e.key !== "Enter") return;
    // Mit Zusatztaste gehoert die Kombination dem Browser (Verlauf, Zeilenende,
    // Textauswahl) -- die wird nicht uebernommen.
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    if (state.view !== "model" || overlayOpen()) return;
    if (isTypingTarget()) return;
    const modal = byId("modal-root");
    if (modal && modal.childElementCount) return;   // Dialog hat Vorrang
    if (!dir) {
      // Enter nur aus dem Kontrollfluss heraus: liegt der Fokus schon auf einem
      // Bedienelement, ist Enter dessen Ausloeser und darf nicht abgefangen
      // werden.
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "BUTTON" || tag === "A") return;
      if (focusStepCard()) e.preventDefault();
      return;
    }
    // Pfeiltasten scrollen sonst die Seite, waehrend die Auswahl wandert.
    if (moveSelection(dir)) e.preventDefault();
  });
  const apiInput = byId("api-base");
  apiInput.value = state.apiBase;
  apiInput.addEventListener("change", async () => {
    // Nur eine Adresse uebernehmen, hinter der wirklich ein ProcWorks-Kern
    // antwortet: Eine verirrte Eingabe („4“) legte sonst still jeden
    // Aufruf lahm und blieb im Browser gespeichert.
    const candidate = apiInput.value.trim() || defaultApiBase();
    if (!(await isProcWorksApi(candidate))) {
      toast("err", "Keine ProcWorks-API unter dieser Adresse",
        [`${candidate} antwortet nicht wie ein ProcWorks-Server. Die bisherige Adresse bleibt: ${state.apiBase}`]);
      apiInput.value = state.apiBase;
      return;
    }
    state.apiBase = candidate;
    localStorage.setItem("apiBase", state.apiBase);
    await boot();
  });
  const tokenInput = byId("auth-token");
  tokenInput.value = state.token;
  tokenInput.addEventListener("change", () => { setToken(tokenInput.value); });
  const logoutBtn = byId("logout-btn");
  if (logoutBtn) logoutBtn.addEventListener("click", () => { logout(); });
  wireTheme();
}

/**
 * Verdrahtet die Farbschema-Knoepfe (Dunkel/Hell) der Sidebar und markiert den
 * aktuell aktiven. Rein clientseitig -- kein API-Aufruf, kein boot().
 */
function wireTheme() {
  document.querySelectorAll(".theme-btn").forEach((btn) => {
    btn.addEventListener("click", () => setTheme(btn.dataset.themeChoice));
  });
  applyTheme(state.theme); // aktiven Knopf markieren, nun da er im DOM ist
}

// --------------------------------------------------------------------------
// Start im Ausfall: Wiederholung mit wachsendem Abstand
// --------------------------------------------------------------------------

/** Abstand vor dem ersten erneuten Startversuch nach einem Ausfall (ms). */
const BOOT_RETRY_FIRST_MS = 3000;
/** Obergrenze des Abstands zwischen zwei Startversuchen (ms). */
const BOOT_RETRY_MAX_MS = 30000;

/**
 * Geplante Startwiederholung: ``timer`` (oder ``null``) und der Abstand fuer
 * die naechste Planung. Ein erfolgreicher Start setzt ``delay`` zurueck.
 * @type {{timer: (number|null), delay: number}}
 */
let bootRetry = { timer: null, delay: BOOT_RETRY_FIRST_MS };

/**
 * Plant nach einem Ausfall beim Start einen neuen Versuch (``retryBoot``).
 *
 * Ohne erfolgreichen Start laufen weder Live-Abfrage noch Zeit-Tick -- eine im
 * Ausfall geladene Seite haette sich sonst nie verbunden. Der Abstand
 * verdoppelt sich je Fehlschlag bis ``BOOT_RETRY_MAX_MS``, damit eine lange
 * stehende API nicht im Sekundentakt gefragt wird. Eine schon geplante
 * Wiederholung wird ersetzt (nie zwei nebeneinander).
 *
 * @returns {number} der geplante Abstand in ms.
 */
function scheduleBootRetry() {
  if (bootRetry.timer) clearTimeout(bootRetry.timer);
  const delay = bootRetry.delay;
  bootRetry.timer = setTimeout(retryBoot, delay);
  bootRetry.delay = Math.min(delay * 2, BOOT_RETRY_MAX_MS);
  return delay;
}

/** Nimmt eine geplante Startwiederholung zurueck; ohne geplante ein No-op. */
function cancelBootRetry() {
  if (bootRetry.timer) clearTimeout(bootRetry.timer);
  bootRetry.timer = null;
}

/**
 * Fuehrt die geplante Startwiederholung aus (Ziel des Zeitgebers).
 * @returns {Promise<void>} der Startversuch.
 */
function retryBoot() {
  bootRetry.timer = null;
  return boot();
}

// --- Wartet eine Anmeldung noch auf ihre Bestaetigung? -----------------------

/**
 * true, solange der Server zum geltenden Token weder die Person genannt noch es
 * abgelehnt hat. Gesetzt von ``adoptSession`` und ``boot``, geklaert von
 * ``loadPrincipal``.
 */
let personUnconfirmed = false;

/**
 * Gibt es eine Anmeldung, deren Person noch nicht feststeht?
 *
 * Gilt fuer jede Anmeldung mit Token, gleich woher (Passwort, Demo, Firmenkonto,
 * von Hand). Dann zeichnet keine Sicht, und Kopfzeile und Fuss nennen niemanden.
 * @returns {boolean} false ohne Token (offener Betrieb, Anmeldemaske), nach der
 *   Bestaetigung und nach einer 401.
 */
function awaitsPerson() {
  return personUnconfirmed && !!state.token && !state.principal;
}

/** Nach dieser Zeit ohne Antwort sagt der Schirm, worauf er wartet (ms). */
const CONFIRMATION_PATIENCE_MS = 3000;

/** Zeitgeber fuer ``announceSlowConfirmation`` (oder ``null``). */
let confirmationTimer = null;

/**
 * Beobachtet, ob die Bestaetigung der Anmeldung ausbleibt. Ohne Token oder wenn
 * schon beobachtet wird, geschieht nichts -- die Frist beginnt nie von vorn.
 */
function watchConfirmation() {
  if (confirmationTimer || !state.token) return;
  confirmationTimer = setTimeout(announceSlowConfirmation, CONFIRMATION_PATIENCE_MS);
}

/** Beendet die Beobachtung: Die Antwort ist da, oder die Anmeldung ist beendet. */
function stopConfirmationWatch() {
  if (confirmationTimer) clearTimeout(confirmationTimer);
  confirmationTimer = null;
}

/**
 * Der Server antwortet gar nicht (etwa eine angehaltene Datenbank): Zeigt den
 * Warteschirm, den sonst eine Absage bringt, samt „Abmelden“.
 *
 * Die laufende Abfrage bleibt unberuehrt, und es beginnt keine zweite: Ihre
 * Antwort entscheidet in ``boot``, wie es weitergeht. Eine Person, die ``boot``
 * gerade erneut pruefen laesst, gilt so lange nicht als bestaetigt.
 */
function announceSlowConfirmation() {
  confirmationTimer = null;
  state.principal = null;
  state.startPending = true;
  showStartPending(true);
}

/**
 * Zeigt statt einer Sicht den Hinweis, dass der Start auf den Server wartet.
 *
 * Solange die Anmeldung nicht geprueft ist, zeichnet keine Sicht: Sie haette
 * nur Fehlerzustaende fuer Bereiche gezeigt, deren Rechte niemand kennt. Das
 * Menue ist leer (``applyRoleNav`` ohne Anmeldung), das Token-Feld
 * verborgen -- ob es gebraucht wird, sagt erst die Serverkonfiguration.
 *
 * Kopfzeile und Demo-Leiste werden geleert: Sie koennen noch die Person nennen,
 * die vor einem Rollenwechsel angemeldet war.
 *
 * @param {boolean} [unconfirmed] true, wenn eine Anmeldung vorliegt und nur ihre
 *   Bestaetigung aussteht -- dann steht das da statt des allgemeinen Ausfalls.
 */
function showStartPending(unconfirmed) {
  syncTokenField();
  renderUser();
  applyRoleNav();
  byId("view-title").textContent = "ProcWorks";
  byId("view-sub").textContent = "";
  drawnView = null;
  const content = byId("content");
  clear(content);
  clear(byId("schema-picker"));
  const demoBar = byId("demo-banner");
  if (demoBar) demoBar.remove();
  reserveDemoBannerSpace(null);
  content.appendChild(unconfirmed
    ? el("div", { class: "warn-banner", role: "alert" },
      findingText({ code: "AUTH.sign-in-unconfirmed", params: {} }, { withHint: true }))
    : outageBanner());
  content.appendChild(emptyState(
    "Die Anwendung startet, sobald der Server antwortet \u2013 neue Versuche laufen automatisch."));
}

/**
 * Startet die Anwendung fuer die Anmeldung, die gerade gilt (Laden der Seite,
 * nach jeder Anmeldung, neue API-Adresse, Wiederholung nach einem Ausfall).
 *
 * Endet diese Anmeldung waehrend des Starts oder loest eine andere sie ab,
 * endet auch der Start, ohne zu melden oder zu zeichnen: Die Anmeldemaske steht
 * schon da, oder die neue Anmeldung startet selbst.
 *
 * Bleibt die Bestaetigung aus, wartet der Start sichtbar (``showStartPending``):
 * nach einer Absage des Servers mit neuen Versuchen, ohne jede Antwort nach
 * ``CONFIRMATION_PATIENCE_MS``. Der Warteschirm bleibt stehen, bis der Server die
 * Person nennt oder das Token ablehnt.
 *
 * @returns {Promise<void>} wirft nie; ein Ausfall plant eine Wiederholung.
 */
async function boot() {
  if (sessionPhase === "closed") sessionPhase = "open";
  // Ein ausdruecklicher Start (Anmeldung, neue API-Adresse) ersetzt eine
  // geplante Wiederholung.
  cancelBootRetry();
  personUnconfirmed = !!state.token;
  watchConfirmation();
  // Neuladen/Lesezeichen: die Sicht der Adresse oeffnen (das Recht prueft
  // applyRoleNav, sobald die Anmeldung feststeht).
  adoptRouteFromUrl();
  try {
    const health = await api.get("/health");
    setConnected(true);
    if (!state.token) state.startPending = false;
    showVersion(health && health.version);
    await loadAuthConfig();
    // OIDC-Rücksprung (JWT-Modus): einen mitgebrachten ?code= sofort gegen
    // ein Token einlösen, bevor irgendeine Gate-Entscheidung fällt.
    if (state.oidc) await completeOidcLogin();
    // JWT-Modus mit konfiguriertem Firmen-Login: ohne Token die Anmeldekarte
    // zeigen (der manuelle Token-Weg bleibt über die Seitenleiste offen).
    if (state.authMode === "jwt" && state.oidc && !state.token) {
      renderUser();  // „nicht angemeldet“: Ohne Token wird nichts geprueft
      showOidcLoginOverlay();
      return;
    }
    // In password mode an unauthenticated visitor must log in first; the rest
    // of the app stays hidden behind the overlay until /auth/me succeeds.
    if (state.passwordLogin && !state.token) {
      // Public demo: silently auto-login as the modeler so the visitor lands
      // straight in the editor. Attempted once; on failure fall back to the
      // normal login overlay so the demo is never a dead end.
      let autologged = false;
      if (state.demo && state.demoAutologin && !state.demoAutologinTried) {
        state.demoAutologinTried = true;
        autologged = await demoLoginAs(state.demoAutologin);
        if (autologged === null) return;
      }
      if (!autologged) {
        renderUser();
        showLoginOverlay();
        return;
      }
    }
    watchConfirmation();  // fuer eine Anmeldung, die eben erst entstand
    const checked = state.token;
    // Auch beendet: „Abmelden“ im Firmen-Login beginnt sofort einen neuen Start
    // ohne Token -- dieser hier fragte sonst in dessen Namen weiter.
    if (!(await loadPrincipal()) || sessionOver() || isStaleSession(checked)) return;
    stopConfirmationWatch();
    if (awaitsPerson()) {
      // Es gibt eine Anmeldung, aber der Server nennt die Person gerade nicht
      // (Ausfall, 5xx; eine 401 ist oben schon erledigt). Das sagt nichts gegen
      // das Token: Es bleibt gemerkt, und der Start wird mit ihm wiederholt.
      state.startPending = true;
      scheduleBootRetry();
      showStartPending(true);
      return;
    }
    state.startPending = false;
    syncTokenField();
    // Erst jetzt ist der Server wirklich wieder da: ``/health`` antwortet auch,
    // waehrend die Datenbank dahinter steht.
    bootRetry.delay = BOOT_RETRY_FIRST_MS;
    // Erstpasswort noch nicht ersetzt (etwa Neuladen direkt nach der ersten
    // Anmeldung): Der Kern laesst bis zum Wechsel nur /auth/me, den Wechsel
    // und das Abmelden zu. Statt die Anwendung zu laden und lauter Absagen
    // einzusammeln, gleich den Pflichtdialog zeigen; nach dem Wechsel ruft er
    // boot() erneut.
    if (state.principal && state.principal.must_change) {
      // Wartet der Pflichtdialog schon auf seine Antwort, bleibt genau dieser:
      // In eine frische Karte kaeme das Ergebnis nicht (``overlayWaits``).
      if (!overlayWaits()) showChangePasswordOverlay(true);
      return;
    }
    // Ebenso der freiwillige Dialog, etwa wenn ein nach einem Ausfall
    // wiederholter Start in einen laufenden Wechsel faellt.
    if (!overlayWaits()) hideOverlay();
    if (state.demo) mountDemoBanner();
    await loadSchemas();
    await refreshSchema();
    // Nach einem Neuladen beim zuletzt gewaehlten Vorgang bleiben (nur
    // derselbe Login, nur dieser Tab -- siehe rememberInstance).
    await restoreInstance();
    // Personenverzeichnis ueber alle Organisationen: Namen in Aufgaben-,
    // Audit- und Monitoring-Sichten sollen nicht davon abhaengen, welcher
    // Prozess oben gewaehlt ist ("Meine Aufgaben" zeigte sonst interne IDs).
    await loadAgentDirectory();
    // Baseline the live-update revision to "now" so the first poll only fires on
    // genuinely new progress, then start the background auto-refresh.
    try {
      const res = await api.get("/monitoring/revision");
      state.revision = res && typeof res.revision === "number" ? res.revision : 0;
    } catch (_e) { /* keep current baseline */ }
    startLiveUpdates();
    // Erstkontakt: die zur Rolle passende gefuehrte Tour anbieten, sofern sie
    // noch nicht erledigt oder dreimal verschoben wurde. In der oeffentlichen
    // Demo greift derselbe Pfad, weil sich der Besucher dort automatisch
    // anmeldet.
    if (typeof Tour !== "undefined") Tour.maybeOffer();
    // Nur in der oeffentlichen Demo wirksam: Umfrage auch beim Verlassen des
    // Tabs anbieten, nicht erst am "Demo beenden"-Knopf.
    installExitIntentSurvey();
  } catch (err) {
    if (err && err.sessionExpired && err.noticeShown) return;
    stopConfirmationWatch();
    // „Getrennt“ nur, wenn wirklich kein ProcWorks-Server geantwortet hat
    // (Ausfall oder falsche Adresse). Jeder andere Fehler -- eine Ablehnung,
    // ein 500 des Kerns, ein Fehler im Client -- nennt seinen Grund.
    if (err && (err.unreachable || err.notProcWorks)) setConnected(false);
    toastError(err);
    // Ausfall (keine Antwort, Gateway-Fehler): neu versuchen. Ohne gepruefte
    // Anmeldung ist das nicht der offene Modus -- statt einer Sicht steht der
    // Hinweis da.
    if (err && err.unreachable) {
      scheduleBootRetry();
      if (!state.principal) {
        state.startPending = true;
        showStartPending();
        return;
      }
    } else if (state.startPending) {
      // Der Warteschirm steht schon da und verspricht neue Versuche.
      scheduleBootRetry();
      showStartPending(awaitsPerson());
      return;
    }
    // Kein Ausfall: Die Sicht nennt den Grund, statt leer zu bleiben.
    personUnconfirmed = false;
  }
  render();
}

wireNav();
watchInert();
boot();
