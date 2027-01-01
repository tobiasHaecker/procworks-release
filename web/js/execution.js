// SPDX-License-Identifier: BUSL-1.1
"use strict";

/* ProcWorks Web-Client - Ausfuehrung.
 *
 * Die Ausfuehrungssicht: Vorgaenge starten, Schritte uebernehmen und
 * abschliessen, Instanzdaten und Ad-hoc-Aenderungen.
 *
 * Klassisches Skript ohne Build: index.html laedt es in fester Reihenfolge
 * vor app.js, alle Skripte teilen sich den globalen Gueltigkeitsbereich.
 * Beim Laden ausgefuehrter Code darf nur Deklarationen aus diesem oder
 * einem frueher geladenen Skript verwenden.
 */

// --------------------------------------------------------------------------
// View: Ausfuehrung
// --------------------------------------------------------------------------

async function viewRun() {
  // Beim Neuzeichnen bleibt der alte Inhalt bis zum fertigen Laden stehen
  // (beginViewContent in core.js); ein Sichtwechsel beginnt leer.
  const content = beginViewContent();
  if (!state.schema) { content.appendChild(emptyState("Kein Schema ausgew\u00E4hlt.")); return; }
  const schema = state.schema;

  const header = el("div", { class: "panel" },
    el("div", { class: "panel-h" },
      el("h2", null, schema.name), el("span", { class: "sub" }, `v${schema.version}`), lifecyclePill(schema),
      el("span", { class: "spacer", style: "flex:1" }),
      schema.lifecycle_state === "RELEASED"
        ? el("button", { class: "btn small primary", onClick: () => startInstance(schema) }, "\u25B6 Instanz starten")
        : hasRole("modeler", "admin")
          ? el("button", { class: "btn small", onClick: () => startInstance(schema) }, "\u25B6 Test-Instanz starten")
          : el("span", { class: "muted", style: "font-size:12px" }, "Nur freigegebene Schemata sind instanziierbar.")));
  content.appendChild(header);

  // Gewaehlt, aber (noch) nicht geladen -- etwa nach einem Ausfall beim
  // Wechsel: hier nachladen. Gelingt es nicht, steht der Grund da, nie das
  // Detail eines anderen Vorgangs.
  if (state.instanceId && !state.instance) {
    try { await loadInstance(state.instanceId); }
    catch (err) {
      if (!dropUnreadableInstance(err)) { content.appendChild(instanceLoadError(err)); return; }
    }
  }
  if (!state.instance) {
    content.appendChild(emptyState("Keine Instanz geladen. Starte eine Instanz oder w\u00E4hle eine im Monitoring."));
    return;
  }
  await renderInstanceDetail(content, true);
}

/**
 * Startet einen Vorgang und zeigt ihn.
 *
 * Das Modell kommt aus dem gezeichneten Knopf, nicht aus der Auswahl: Beim
 * Neuzeichnen steht der bisherige Inhalt, bis der neue geladen ist.
 *
 * Laesst sich der gestartete Vorgang nicht gleich laden, erscheint der Grund
 * als Meldung und an der Stelle des Details -- nicht der zuvor geoeffnete
 * Vorgang.
 *
 * Die Kopfzeile nennt danach das Modell des gestarteten Vorgangs: Ein Wechsel,
 * der beim Druck auf den Knopf noch lud, verfaellt, auch wenn er inzwischen
 * ankam. Wer **nach** dem Druck ein Modell waehlt, bekommt es
 * (``watchSchemaChoice``); der gestartete Vorgang steht dann mit seinem eigenen
 * Modell da, wie bei einer Wahl kurz danach. Lehnt der Kern den Start ab,
 * bleibt die Wahl unberuehrt.
 * @param {object} [schema] das Modell, neben dessen Namen der Knopf steht
 * @returns {Promise<void>}
 */
async function startInstance(schema = state.schema) {
  const chosenSince = watchSchemaChoice();
  let inst;
  try { inst = await api.post(`/schemas/${schema.id}/instances`); }
  catch (err) { toastError(err); return; }
  if (!chosenSince()) dropSchemaSwitch();
  try {
    await loadInstance(inst.id);
    if (state.instanceId === inst.id && state.schemaId !== schema.id && !chosenSince()) {
      await switchSchema(schema.id);
    }
    render();
    toast("ok", inst.is_test ? "Test-Instanz gestartet" : "Instanz gestartet",
      [`${instanceCaption(inst, schema)} \u00B7 ${inst.id}`]);
  } catch (err) { toastError(err); render(); }
}

/**
 * Waehlt einen Vorgang und laedt ihn samt Arbeitsliste.
 *
 * ``state.instance`` ist danach der gewaehlte Vorgang oder ``null``, nie ein
 * anderer: Uebernommen wird erst, wenn beide Antworten da sind. Scheitert ein
 * Wechsel, faellt der bisherige Vorgang aus dem Zustand; beim Nachladen
 * desselben Vorgangs bleibt sein letzter Stand stehen. Wurde inzwischen ein
 * anderer gewaehlt (oder abgemeldet), verfaellt die Antwort, auch ein Fehler.
 *
 * @param {string} id Vorgang
 * @returns {Promise<void>}
 * @throws {*} der Fehler von ``request``; ``state.instanceId`` nennt dann
 *   weiter den gewaehlten Vorgang (``dropUnreadableInstance`` nimmt ihn bei
 *   404/403 heraus).
 */
async function loadInstance(id) {
  state.instanceId = id;
  let instance, worklist;
  try {
    instance = await api.get(`/instances/${id}`);
    worklist = await api.get(`/instances/${id}/worklist`);
  } catch (err) {
    if (state.instanceId !== id) return;
    if (state.instance && state.instance.id !== id) {
      state.instance = null;
      state.worklist = null;
    }
    throw err;
  }
  if (state.instanceId !== id) return;
  state.instance = instance;
  state.worklist = worklist;
  rememberInstance(id);
}

/**
 * Steht anstelle des Details, wenn der gewaehlte Vorgang (oder sein Modell)
 * nicht geladen werden konnte.
 * @param {*} err Fehler von ``request``
 * @returns {HTMLElement} Panel mit dem Grund (``loadErrorState``)
 */
function instanceLoadError(err) {
  return el("div", { class: "panel" }, el("div", { class: "panel-b" },
    loadErrorState(err, "Der gew\u00E4hlte Vorgang konnte nicht geladen werden")));
}

/**
 * Das Modell, nach dem ein geladener Vorgang laeuft -- ohne Anfrage.
 *
 * Die eine Stelle, an der entschieden wird, welches Modell zu einem Vorgang
 * gehoert. Nie das zufaellig in der Kopfzeile gewaehlte: Dessen Schritte und
 * Namen gehoeren zu einem anderen Prozess oder einer anderen Version.
 *
 * @param {?object} inst Vorgang (mit ``schema_id`` und ggf. ``ad_hoc_schema``)
 * @returns {?object} die Ad-hoc-Variante des Vorgangs, sonst das gewaehlte
 *   Modell, wenn es das des Vorgangs ist, sonst das von
 *   ``ensureInstanceModel`` geladene; ``null``, wenn keines davon passt.
 */
function instanceModel(inst) {
  if (!inst) return null;
  if (inst.ad_hoc_schema) return inst.ad_hoc_schema;
  return [state.schema, state.instanceSchema].find((s) => s && s.id === inst.schema_id) || null;
}

/**
 * Stellt sicher, dass das Modell eines Vorgangs geladen ist.
 *
 * Laedt es nur, wenn es nicht schon da ist, und legt es neben der Auswahl ab
 * (``state.instanceSchema``); die Auswahl der Kopfzeile bleibt unberuehrt. Ein
 * Entwurf (Pruefinstanz) wird jedes Mal frisch geholt, er kann sich geaendert
 * haben; freigegebene Modelle sind unveraenderlich.
 *
 * @param {object} inst Vorgang
 * @returns {Promise<object>} das Modell (siehe ``instanceModel``)
 * @throws {*} der Fehler von ``request`` -- der Aufrufer nennt seinen Grund
 *   (``loadErrorState``).
 */
async function ensureInstanceModel(inst) {
  const known = instanceModel(inst);
  if (known && (known !== state.instanceSchema || !isDraft(known))) return known;
  state.instanceSchema = await api.get(`/schemas/${inst.schema_id}`);
  return state.instanceSchema;
}

/** sessionStorage-Schluessel des gewaehlten Vorgangs (siehe ``rememberInstance``). */
const INSTANCE_KEY = "selectedInstance";

/**
 * Merkt den gewaehlten Vorgang fuer ein Neuladen **dieses Tabs**.
 *
 * Nach F5 stand „Keine Instanz geladen“, obwohl man gerade an einem Vorgang
 * war. Gemerkt wird in ``sessionStorage`` (nur dieser Tab, endet mit ihm) und
 * **zusammen mit dem Login**: Ein Vorgang ist personenbezogen -- die naechste
 * Anmeldung darf ihn nie erben, auch nicht ueber einen anderen Tab, der sich
 * inzwischen als jemand anderes angemeldet hat. ``resetSessionState`` und
 * ``dropUnreadableInstance`` loeschen den Eintrag.
 * @param {string} id Vorgang
 */
function rememberInstance(id) {
  const owner = (state.principal && state.principal.subject) || "";
  storageSet(sessionStorage, INSTANCE_KEY, JSON.stringify({ owner, id }));
}

/** Vergisst den gemerkten Vorgang (Abmelden, Login-Wechsel, nicht mehr lesbar). */
function forgetInstance() {
  try { sessionStorage.removeItem(INSTANCE_KEY); } catch (_e) { /* nur Komfort */ }
}

/**
 * Laedt beim Start den gemerkten Vorgang wieder -- nur fuer denselben Login.
 *
 * Gehoert der Eintrag einem anderen Login (oder ist er unlesbar), wird er
 * verworfen und nichts geladen. Verweigert der Kern den Vorgang (404/403:
 * geloescht oder nicht mehr einsehbar), erscheint der Hinweis aus
 * ``dropUnreadableInstance``; bei anderen Fehlern bleibt die Auswahl leer.
 * Der Prozess des Vorgangs wird mitgewaehlt, damit die Ausfuehrung ihn zeigt.
 * @returns {Promise<boolean>} true, wenn ein Vorgang wiederhergestellt wurde
 */
async function restoreInstance() {
  if (state.instanceId) return false;
  let saved = null;
  try { saved = JSON.parse(storageGet(sessionStorage, INSTANCE_KEY) || "null"); } catch (_e) { saved = null; }
  const owner = (state.principal && state.principal.subject) || "";
  if (!saved || !saved.id || saved.owner !== owner) { forgetInstance(); return false; }
  try {
    await loadInstance(saved.id);
  } catch (err) {
    // 404/403: der Vorgang ist weg bzw. nicht lesbar -> vergessen (mit Hinweis).
    // Jeder andere Fehler (Ausfall beim Neuladen): nichts anzeigen, aber den
    // Bezug in sessionStorage behalten -- das naechste Laden stellt ihn her.
    if (!dropUnreadableInstance(err)) { state.instanceId = null; state.instance = null; state.worklist = null; }
    return false;
  }
  // Inzwischen von Hand ein anderer Vorgang geoeffnet: Diese Wahl gilt.
  if (state.instanceId !== saved.id) return false;
  if (state.instance.schema_id !== state.schemaId) {
    // Ein Fehler hier darf den Start nicht abbrechen (sonst liefe etwa die
    // Live-Aktualisierung nie an): dann eben ohne wiederhergestellten Vorgang.
    // Der vorher gewaehlte Prozess bleibt dabei unberuehrt (``switchSchema``).
    try {
      if (await switchSchema(state.instance.schema_id) === "done") renderSchemaPicker();
    } catch (_e) {
      state.instanceId = null; state.instance = null; state.worklist = null;
      forgetInstance();
      return false;
    }
  }
  return true;
}

/**
 * Zeichnet das Detail des geladenen Vorgangs (``state.instance``): Live-Karte,
 * Arbeitsliste, Daten, Ad-hoc-Anpassung, Migration und Verlauf.
 *
 * Gezeichnet wird immer mit dem Modell des Vorgangs (``ensureInstanceModel``);
 * es kann ein anderes sein als das in der Kopfzeile gewaehlte (andere
 * Auswahl, nach einer Migration). Laesst es sich nicht laden, steht statt
 * eines fremden Graphen der Grund da; der Vorgang bleibt gewaehlt.
 *
 * @param {HTMLElement} container nimmt das Detail auf
 * @param {boolean} withActions Aktionen anbieten (sonst nur Anzeige)
 * @returns {Promise<void>}
 */
async function renderInstanceDetail(container, withActions) {
  const inst = state.instance;
  const wl = state.worklist;
  // Schema, gegen das die Instanz laeuft (ggf. Ad-hoc-Variante)
  let runSchema;
  try { runSchema = await ensureInstanceModel(inst); }
  catch (err) { container.appendChild(instanceLoadError(err)); return; }
  const statePill = statePillFor(inst.state);

  const graphPanel = el("div", { class: "panel" },
    el("div", { class: "panel-h" }, el("h2", null, "Live-Prozesslandkarte"), el("span", { class: "sub", title: `Kennung: ${inst.id}` }, instanceCaption(inst, runSchema)), statePill,
      inst.is_test ? el("span", { class: "pill pill-amber", title: "Test-Instanz \u2013 nicht im Monitoring gez\u00E4hlt" }, "TEST") : null),
    el("div", { class: "panel-b" }, renderGraph(runSchema, { instance: inst })));

  // Worklist
  // ``data-focus-region``/``data-row-key``: Der Fokus auf dem Knopf eines
  // Schritts uebersteht das Neuzeichnen (restoreViewState in core.js) und
  // springt nicht auf den gleich beschrifteten Knopf eines anderen Schritts,
  // wenn ein Schritt davor wegfaellt; ist der Schritt weg, landet er hier.
  const wlBody = el("div", { class: "panel-b", "data-focus-region": "worklist" });
  // Zustaendigkeit je bereitem Schritt (aus der Bearbeiterregel, inkl.
  // Vertretung). Die Instanz-Sicht zeigt weiter ALLE bereiten Schritte (E1:
  // Transparenz), aber sie sagt, wer zustaendig ist, und bietet das Abschliessen
  // nur passend an -- vorher stand bei jedem Schritt „Abschliessen“, egal fuer wen.
  const eligibleOf = idMap();
  let openTasks = [];
  // Ohne Aufgabenliste ist die Zustaendigkeit unbekannt -- dann kein
  // „niemand zustaendig“ (das waere eine Behauptung), sondern gar kein Hinweis.
  let eligibleLoaded = true;
  if (inst.state !== "COMPLETED") {
    try {
      openTasks = await api.get(`/instances/${inst.id}/tasks`);
      openTasks.forEach((t) => { eligibleOf[t.node_id] = t.eligible_agents || []; });
    } catch (e) { eligibleLoaded = false; /* best effort: Abschliessen bleibt angeboten */ }
  }
  if (inst.state === "COMPLETED") {
    wlBody.appendChild(el("div", { class: "ok-banner" }, "\u2713 Instanz abgeschlossen \u2013 jeder Schritt ist erledigt oder \u00FCbersprungen."));
  } else {
    (wl.ready_activities || []).forEach((nid) => {
      const node = runSchema.nodes[nid];
      // E1/E2: Transparenz statt Verstecken \u2013 die Instanz-Sicht zeigt alle
      // bereiten Schritte samt Inhaber und Detailzustand (Pause/Scheitern
      // inkl. Begr\u00FCndung); die pers\u00F6nlichen Listen filtern.
      const owner = (inst.claimed_by || idMap())[nid];
      const nodeDetail = (inst.node_details || idMap())[nid];
      const detailTag = nodeDetail === "SUSPENDED"
        ? el("span", { class: "tag" }, "angehalten")
        : nodeDetail === "FAILED"
          ? el("span", { class: "tag" }, "gescheitert: " + ((inst.node_detail_reason || idMap())[nid] || "ohne Begr\u00FCndung"))
          : null;
      const action = withActions ? completionActionFor(inst, nid, node, eligibleOf[nid], runSchema) : null;
      wlBody.appendChild(el("div", { class: "worklist-item", "data-row-key": "step:" + nid },
        el("span", { class: "name" }, node ? nodeCaption(node) : nid),
        owner
          ? el("span", { class: "tag" }, "\u00FCbernommen von " + agentNameOf(owner))
          : el("span", { class: "tag" }, "bereit"),
        eligibleOf[nid] && eligibleOf[nid].length
          ? el("span", { class: "tag muted", title: eligibleOf[nid].map(agentNameOf).join(", ") }, "zust\u00E4ndig: " + responsibleSummary(eligibleOf[nid]))
          : eligibleLoaded ? unstaffedTag(runSchema, nid) : null,
        detailTag,
        action));
    });
    if (!(wl.ready_activities || []).length) {
      wlBody.appendChild(el("div", { class: "muted", style: "font-size:13px" }, "Keine bereiten Schritte (l\u00E4uft automatisch weiter oder wartet auf Teilprozess)."));
    }
  }
  const wlPanel = el("div", { class: "panel" }, el("div", { class: "panel-h" }, el("h2", null, "Arbeitsliste")), wlBody);

  // Datenwerte
  const dataRows = Object.entries(inst.data_values || {}).map(([k, v]) => {
    const elem = runSchema.data_elements[k];
    return [elem ? elem.name : k, formatValue(elem, v)];
  });
  // Daten koennen direkt nach dem Start eingegeben werden – unabhaengig davon,
  // ob schon eine Aktivitaet aktiviert wurde.
  // „Daten eingeben“ nur, wo der Kern es grundsaetzlich erlaubt (Spiegel von
  // _authorize_data_write, nur Sichtbarkeit): Schreibrolle vorausgesetzt;
  // dann Modellierer/Admin, jeder Test-Vorgang, wer fuer andere handeln darf
  // (offener/Token-Modus, Rolle integration) oder eine Person mit eigenem
  // offenem Schritt: von ihr uebernommen, oder frei und sie ist zustaendig --
  // was jemand anderes uebernommen hat, ist dessen Arbeit. Kam die
  // Aufgabenliste nicht, bleibt der Knopf. Den Einzelfall entscheidet weiter
  // der Kern und erklaert eine Ablehnung.
  const meAgent = state.principal && state.principal.agent_id;
  const ownOpenStep = !!meAgent && hasRole("operator") && (!eligibleLoaded
    || openTasks.some((t) => (t.claimed_by ? t.claimed_by === meAgent
      : (t.eligible_agents || []).includes(meAgent))));
  const canEditData = withActions && inst.state !== "COMPLETED"
    && hasRole("operator", "modeler", "admin")
    && (hasRole("modeler", "admin") || inst.is_test || mayActForOthers() || ownOpenStep)
    && Object.values(runSchema.data_elements || {}).some((e) => e.source !== "EXTERNAL");
  const dataPanel = el("div", { class: "panel" },
    el("div", { class: "panel-h" }, el("h2", null, "Instanzdaten"),
      canEditData ? el("span", { class: "spacer", style: "flex:1" }) : null,
      canEditData ? el("button", { class: "btn small", onClick: () => openInstanceDataForm(runSchema, inst) }, "Daten eingeben") : null),
    el("div", { class: "panel-b" }, dataRows.length ? table(["Element", "Wert"], dataRows) : emptyState("Noch keine Werte.")));

  // Audit-Timeline (Schritt 15)
  const audit = await loadPart(() => api.get(`/instances/${inst.id}/audit`), []);
  const events = audit.value;
  const tlBody = el("div", { class: "panel-b" });
  if (!audit.ok) {
    tlBody.appendChild(loadErrorState(audit.error, "Der Verlauf konnte nicht geladen werden"));
  } else if (!events.length) {
    tlBody.appendChild(emptyState("Noch keine Ereignisse aufgezeichnet."));
  } else {
    const tl = el("div", { class: "timeline" });
    // Spaltenkopf: der Bearbeiter (Akteur) steht in einer eigenen Spalte.
    tl.appendChild(el("div", { class: "tl-item tl-head" },
      el("span", { class: "tl-time" }, "Zeit"),
      el("span", { class: "tl-type" }, "Ereignis"),
      el("span", { class: "tl-actor" }, "Bearbeiter"),
      el("span", { class: "tl-meta" }, "Detail")));
    events.forEach((ev) => {
      tl.appendChild(el("div", { class: "tl-item" },
        el("span", { class: "tl-time" }, fmtTimestamp(ev.timestamp)),
        el("span", { class: "tl-type" }, eventLabel(ev.event_type)),
        el("span", { class: "tl-actor" }, auditActorLabel(ev)),
        el("span", { class: "tl-meta" }, auditDetailText(ev))));
    });
    tlBody.appendChild(tl);
  }
  const timelinePanel = el("div", { class: "panel" },
    el("div", { class: "panel-h" }, el("h2", null, "Audit-Verlauf"),
      el("span", { class: "sub" }, audit.ok ? countLabel(events.length, "Ereignis", "Ereignisse") : "nicht geladen")),
    tlBody);

  // Ad-hoc-Instanzanpassung (Schema-Evolution einer einzelnen Instanz, R1/R2).
  // Der Modellierer darf eine laufende Instanz an die Realitaet anpassen, ohne
  // das freigegebene Schema zu aendern. Angeboten werden nur Aenderungen im
  // noch nicht ausgefuehrten Bereich (R1); der Kern prueft zusaetzlich R2.
  const adhocPanel = (withActions && hasRole("modeler", "admin") && inst.state !== "COMPLETED")
    ? renderAdhocPanel(runSchema, inst)
    : null;

  // Neuere freigegebene Version vorhanden? Dann Migration anbieten (derselbe
  // Assistent wie in der Modellieren-Sicht, auf diese eine Instanz beschraenkt).
  const migratePanel = (withActions && hasRole("operator", "modeler", "admin")
      && inst.state === "RUNNING" && !inst.is_test && !inst.parent_instance_id)
    ? await instanceMigrationPanel(inst)
    : null;

  container.appendChild(el("div", { class: "grid-2" }, graphPanel, el("div", null, migratePanel, wlPanel, dataPanel, adhocPanel, timelinePanel)));
}

// Panel fuer die Ad-hoc-Anpassung einer einzelnen Instanz. Die Auswahl der
// erlaubten Ziele spiegelt R1 aus procworks.adhoc wider (nur der noch nicht
// ausgefuehrte Bereich ist aenderbar); der Kern setzt R1 und R2 verbindlich
// durch, die UI bietet nur zulaessige Aktionen vorab an.
function renderAdhocPanel(schema, inst) {
  const nodes = schema.nodes || {};
  const reached = (nid) => {
    const s = (inst.node_states || idMap())[nid];
    return s !== undefined && s !== "NOT_ACTIVATED";
  };
  const edgeSignaled = (source, target) => {
    const st = (inst.edge_states || idMap())[`${source}->${target}`];
    return st !== undefined && st !== "NOT_SIGNALED";
  };
  const out = (nid) => (schema.edges || []).filter((e) => e.source === nid);
  const inc = (nid) => (schema.edges || []).filter((e) => e.target === nid);

  // R1 fuer Einfuegen: Anker != END, genau eine ausgehende, noch nicht
  // signalisierte Kante, Nachfolger noch nicht erreicht.
  const insertAnchors = Object.values(nodes).filter((n) => {
    if (n.type === "END") return false;
    const o = out(n.id);
    if (o.length !== 1) return false;
    const succ = o[0].target;
    return !edgeSignaled(n.id, succ) && !reached(succ);
  });
  // R1 fuer Umbenennen: ACTIVITY/SUBPROCESS, noch nicht erreicht.
  const renameTargets = Object.values(nodes).filter(
    (n) => (n.type === "ACTIVITY" || n.type === "SUBPROCESS") && !reached(n.id));
  // R1 fuer Entfernen: serielle ACTIVITY (eine rein/eine raus), noch nicht
  // erreicht -- und nicht Teil einer Vier-Augen-Regel (``R1.four-eyes``).
  const deleteCandidates = Object.values(nodes).filter(
    (n) => n.type === "ACTIVITY" && !reached(n.id) && inc(n.id).length === 1 && out(n.id).length === 1);
  const deleteTargets = deleteCandidates.filter((n) => !adhocDeleteBlockReason(schema, n.id));
  const deleteBlocked = deleteCandidates.map((n) => adhocDeleteBlockReason(schema, n.id)).filter(Boolean);

  const body = el("div", { class: "panel-b" });
  body.appendChild(el("p", { class: "muted", style: "font-size:13px;margin-top:0" },
    "Passt diese eine Instanz an die Realit\u00E4t an, ohne das freigegebene Schema zu \u00E4ndern. " +
    "Nur der noch nicht ausgef\u00FChrte Bereich ist \u00E4nderbar (R1); jede \u00C4nderung wird vor der \u00DCbernahme auf Korrektheit gepr\u00FCft (R2)."));
  body.appendChild(el("div", { class: "btn-row" },
    el("button", { class: "btn small", disabled: insertAnchors.length ? null : "disabled",
      onClick: () => openAdhocInsert(schema, inst, insertAnchors) }, "Schritt einf\u00FCgen"),
    el("button", { class: "btn small", disabled: renameTargets.length ? null : "disabled",
      onClick: () => openAdhocRename(schema, inst, renameTargets) }, "Schritt umbenennen"),
    // Nur Vier-Augen-Schritte waeren entfernbar: gesperrt mit Grund statt stumm.
    !deleteTargets.length && deleteBlocked.length
      ? blockedButton("btn small danger", "Schritt entfernen", deleteBlocked.join(" "))
      : el("button", { class: "btn small danger", disabled: deleteTargets.length ? null : "disabled",
        onClick: () => openAdhocDelete(schema, inst, deleteTargets, deleteBlocked) }, "Schritt entfernen")));

  const deltas = inst.ad_hoc_deltas || [];
  if (deltas.length) {
    const list = el("ul", { class: "adhoc-deltas" }, ...deltas.map((d) => el("li", null, d)));
    body.appendChild(el("div", { class: "adhoc-log" },
      el("div", { class: "sub", style: "margin:8px 0 4px" }, "Angewendete Anpassungen"), list));
  }

  return el("div", { class: "panel" },
    el("div", { class: "panel-h" }, el("h2", null, "Instanz anpassen (Ad-hoc)")), body);
}

async function reloadInstance(instId) {
  await loadInstance(instId);
  render();
}

/**
 * Bearbeiterregel, die ein ad hoc eingefuegter Schritt als Vorschlag erbt: die
 * des Ankers bzw. -- ist der Anker ein Gateway oder ohne Regel -- die des
 * naechsten Schritts davor (Rueckweg ueber die erste eingehende Kante).
 * Reine Vorbelegung; ob die Regel passt, prueft der Kern (Z1-Z3, B2).
 * @param {object} schema wirksames Schema der Instanz
 * @param {string} anchorId Knoten, hinter dem eingefuegt wird
 * @returns {{rule: object, from: string}|null} Regel und Schrittname oder null
 */
function adhocSuggestedRule(schema, anchorId) {
  const rules = schema.staff_rules || {};
  const seen = new Set();
  let current = anchorId;
  while (current && !seen.has(current)) {
    seen.add(current);
    if (rules[current]) {
      const n = (schema.nodes || idMap())[current];
      return { rule: rules[current], from: n ? nodeCaption(n) : current };
    }
    const inc = controlEdges(schema).filter((e) => e.target === current);
    current = inc.length ? inc[0].source : null;
  }
  return null;
}

/**
 * Eingabefeld „Anlass" fuer eine Ad-hoc-Aenderung.
 *
 * Eine Ad-hoc-Aenderung legt fest, wie *dieser eine* laufende Vorgang
 * weitergeht; der Kern verlangt deshalb fuer echte Vorgaenge einen Anlass und
 * schreibt ihn mit dem Namen der handelnden Person in den Verlauf. Test-
 * Instanzen schreiben keinen Verlauf -- dort bleibt das Feld freiwillig.
 * @param {object} inst die Instanz, die geaendert wird
 * @returns {{input: HTMLInputElement, field: HTMLElement, value: function(): (string|null)}}
 *   ``value()`` liefert den Anlass oder ``null``, wenn er fehlt, obwohl er
 *   Pflicht ist (dann ist bereits ein Hinweis angezeigt).
 */
function adhocReasonField(inst) {
  const required = !inst.is_test;
  const input = el("input", { type: "text",
    placeholder: required ? "z. B. Kunde verlangt Zusatzpr\u00FCfung" : "optional" });
  const field = el("label", { class: "field" }, required ? "Anlass *" : "Anlass", input);
  const value = () => {
    const text = input.value.trim();
    if (required && !text) {
      toast("err", "Bitte einen Anlass angeben", ["Er steht mit deinem Namen im Verlauf des Vorgangs."]);
      return null;
    }
    return text;
  };
  return { input, field, value };
}

// Ad-hoc: neuen seriellen Schritt hinter einem Anker einfuegen.
//
// Der Schritt braucht eine Bearbeiterregel (B2 im Ad-hoc-Pfad): ohne
// sie stand er zur Laufzeit in keiner Arbeitsliste, und der Vorgang kam nur per
// Aufsichtseingriff weiter. Vorbelegt ist die Regel des Schritts davor
// (``adhocSuggestedRule``); daneben Rollen, Abteilungen und Personen des
// Organisationsmodells. Die Entscheidung trifft der Kern.
function openAdhocInsert(schema, inst, anchors) {
  const anchorSel = el("select", null,
    ...anchors.map((n) => el("option", { value: n.id }, nodeCaptionInContext(schema, n))));
  const labelInput = el("input", { type: "text", placeholder: "Bezeichnung des neuen Schritts" });
  const org = schema.org_model || { roles: idMap(), org_units: idMap(), agents: idMap() };
  const choices = idMap();
  const staffSel = el("select");
  const fillStaff = () => {
    staffSel.innerHTML = "";
    Object.keys(choices).forEach((k) => delete choices[k]);
    const add = (group, key, label, rule) => {
      choices[key] = rule;
      group.appendChild(el("option", { value: key }, label));
    };
    const suggestion = adhocSuggestedRule(schema, anchorSel.value);
    staffSel.appendChild(el("option", { value: "" }, "\u2013 bitte w\u00E4hlen \u2013"));
    if (suggestion) {
      const g = el("optgroup", { label: "Vorschlag" });
      add(g, "SUGGEST", `Wie \u201E${suggestion.from}\u201C: ${describeRule(suggestion.rule, schema)}`, suggestion.rule);
      staffSel.appendChild(g);
    }
    [["Rollen", "ROLE", org.roles], ["Abteilungen", "ORG_UNIT", org.org_units], ["Personen", "AGENT", org.agents]]
      .forEach(([title, kind, entries]) => {
        const list = Object.values(entries || {});
        if (!list.length) return;
        const g = el("optgroup", { label: title });
        list.forEach((x) => add(g, `${kind}:${x.id}`, x.name, { kind, ref: x.id }));
        staffSel.appendChild(g);
      });
    staffSel.value = suggestion ? "SUGGEST" : "";
  };
  anchorSel.addEventListener("change", fillStaff);
  fillStaff();
  const reason = adhocReasonField(inst);
  const body = el("div", { class: "form-grid" },
    el("label", { class: "field" }, "Einf\u00FCgen hinter", anchorSel),
    el("label", { class: "field" }, "Neuer Schritt", labelInput),
    el("label", { class: "field" }, "Bearbeiter *", staffSel),
    reason.field);
  openModal("Schritt einf\u00FCgen (Ad-hoc)", body, async () => {
    const label = labelInput.value.trim();
    if (!label) { toast("info", "Bitte eine Bezeichnung angeben."); return false; }
    const rule = choices[staffSel.value];
    if (!rule) { toast("err", "Bitte festlegen, wer den neuen Schritt bearbeitet."); return false; }
    const why = reason.value();
    if (why === null) return false;
    const payload = { after_node_id: anchorSel.value, label, staff_rule: rule };
    if (why) payload.reason = why;
    try {
      await api.post(`/instances/${inst.id}/adhoc/insert`, payload);
      toast("ok", "Schritt eingef\u00FCgt", [describeRule(rule, schema)]);
      await reloadInstance(inst.id);
    } catch (err) { toastError(err); return false; }
  }, "Einf\u00FCgen");
}

// Ad-hoc: noch nicht erreichten Schritt umbenennen.
function openAdhocRename(schema, inst, targets) {
  const targetSel = el("select", null,
    ...targets.map((n) => el("option", { value: n.id }, nodeCaption(n))));
  const labelInput = el("input", { type: "text", placeholder: "Neue Bezeichnung" });
  const syncLabel = () => {
    const n = schema.nodes[targetSel.value];
    labelInput.value = n ? (n.label || "") : "";
  };
  targetSel.addEventListener("change", syncLabel);
  syncLabel();
  const reason = adhocReasonField(inst);
  const body = el("div", { class: "form-grid" },
    el("label", { class: "field" }, "Schritt", targetSel),
    el("label", { class: "field" }, "Neue Bezeichnung", labelInput),
    reason.field);
  openModal("Schritt umbenennen (Ad-hoc)", body, async () => {
    const label = labelInput.value.trim();
    if (!label) { toast("info", "Bitte eine Bezeichnung angeben."); return false; }
    const why = reason.value();
    if (why === null) return false;
    try {
      await api.post(`/instances/${inst.id}/adhoc/rename`,
        why ? { node_id: targetSel.value, label, reason: why } : { node_id: targetSel.value, label });
      toast("ok", "Schritt umbenannt");
      await reloadInstance(inst.id);
    } catch (err) { toastError(err); return false; }
  }, "Umbenennen");
}

/**
 * Schritte, auf die sich die Vier-Augen-Teile einer Regel beziehen.
 *
 * Gleiche Terme wie im Kern (``assignment.four_eyes_references``):
 * „Vorgesetzte:r des Bearbeiters von X“ ueberall, „Bearbeiter von X“ nur auf
 * einer ausschliessenden Seite (ungerade Zahl rechter ``EXCEPT``-Operanden
 * darueber). Nur Anzeige.
 *
 * @param {object} rule Bearbeiterregel (``kind``, ``ref``, ``operands``)
 * @param {boolean} [excluding] ob ``rule`` auf einer ausschliessenden Seite steht
 * @returns {string[]} Knoten-IDs (leer: kein Vier-Augen-Bezug)
 */
function fourEyesRefs(rule, excluding = false) {
  if (!rule) return [];
  const own = rule.ref && (rule.kind === "NODE_PERFORMING_AGENT_SUPERVISOR"
    || (rule.kind === "NODE_PERFORMING_AGENT" && excluding)) ? [rule.ref] : [];
  const nested = (rule.operands || []).flatMap((o, i) =>
    fourEyesRefs(o, excluding !== (rule.kind === "EXCEPT" && i >= 1)));
  return own.concat(nested);
}

/**
 * Warum sich ``nodeId`` ad hoc nicht entfernen laesst -- oder ``null``.
 *
 * Wie ``R1.four-eyes`` im Kern: Der Schritt traegt selbst eine
 * Vier-Augen-Regel, oder die Regel eines anderen Schritts bezieht sich auf
 * ihn. Der Client bietet ihn dann nicht zum Entfernen an und nennt den
 * Grund; entscheiden tut weiter der Kern.
 *
 * @param {object} schema wirksames Schema des Vorgangs
 * @param {string} nodeId der Schritt
 * @returns {string|null} Erklaerung (Text des Meldungskatalogs) oder ``null``
 */
function adhocDeleteBlockReason(schema, nodeId) {
  const rules = (schema && schema.staff_rules) || {};
  const label = (nid) => {
    const n = ((schema && schema.nodes) || idMap())[nid];
    return n && n.label ? n.label : nid;
  };
  const carried = fourEyesRefs(rules[nodeId]).sort();
  let other = carried[0];
  let relation = "carries";
  if (!other) {
    other = Object.keys(rules).filter((nid) => nid !== nodeId
      && fourEyesRefs(rules[nid]).includes(nodeId)).sort()[0];
    relation = "referenced";
  }
  if (!other) return null;
  return findingText({ code: "R1.four-eyes", params: { node: nodeId, step: label(nodeId),
    other_step: label(other), relation } }, { withHint: true });
}

// Ad-hoc: noch nicht erreichten seriellen Schritt entfernen. ``blocked``:
// Erklaerungen der Schritte, die die Vier-Augen-Regel festhaelt (nicht in der
// Auswahl, damit niemand eine sichere Ablehnung ausloest).
function openAdhocDelete(schema, inst, targets, blocked = []) {
  const targetSel = el("select", null,
    ...targets.map((n) => el("option", { value: n.id }, nodeCaption(n))));
  const reason = adhocReasonField(inst);
  const body = el("div", { class: "form-grid" },
    el("label", { class: "field" }, "Zu entfernender Schritt", targetSel),
    reason.field,
    el("p", { class: "muted", style: "font-size:13px" },
      "Vorg\u00E4nger und Nachfolger werden wieder direkt verbunden."),
    ...blocked.map((why) => el("p", { class: "muted", style: "font-size:13px" }, why)));
  openModal("Schritt entfernen (Ad-hoc)", body, async () => {
    const why = reason.value();
    if (why === null) return false;
    try {
      await api.post(`/instances/${inst.id}/adhoc/delete`,
        why ? { node_id: targetSel.value, reason: why } : { node_id: targetSel.value });
      toast("ok", "Schritt entfernt");
      await reloadInstance(inst.id);
    } catch (err) { toastError(err); return false; }
  }, "Entfernen", { danger: true });
}

/**
 * Warnzeichen fuer einen bereiten Schritt, dessen Bearbeiterregel niemanden
 * findet.
 *
 * Ohne es saehe dieser Fall aus wie ein Schritt ganz ohne Bearbeiterregel: kein
 * „zustaendig"-Eintrag, ein gruenes „Abschliessen" -- und der Schritt taucht in
 * keiner persoenlichen Arbeitsliste auf, ohne dass irgendwo stand, warum. Der
 * haeufigste Grund ist eine relative Regel (Vier-Augen), deren Bezugsschritt per
 * Aufsichtseingriff ohne Bearbeiter erledigt wurde; der Hinweistext nennt genau
 * das, wenn er zutrifft.
 *
 * @param {object} schema Schema der Instanz
 * @param {string} nid Knoten-ID des bereiten Schritts
 * @returns {HTMLElement|null} das Zeichen, oder null ohne Bearbeiterregel
 */
function unstaffedTag(schema, nid) {
  const rule = ((schema || {}).staff_rules || idMap())[nid];
  if (!rule) return null;  // Automatik-/unbesetzter Schritt: kein Widerspruch
  const why = ruleIsRelative(rule)
    ? " Sie bezieht sich auf die Person eines früheren Schritts – wurde dieser als Aufsichtseingriff ohne Bearbeiter abgeschlossen, gibt es diese Person nicht."
    : " Keiner der in Frage kommenden Bearbeiter ist derzeit im Organisationsmodell zu finden.";
  return el("span", { class: "tag warn", title: `Bearbeiterregel: ${describeRule(rule, schema)}.${why} Nur eine Aufsicht kann den Schritt abschließen.` },
    "niemand zuständig");
}

/**
 * Kurzform der Zustaendigen: bis zu zwei Namen, sonst „Name, Name +N“.
 * @param {string[]} agentIds zustaendige Agenten
 * @returns {string}
 */
function responsibleSummary(agentIds) {
  const names = agentIds.map(agentNameOf);
  return names.length <= 2 ? names.join(", ") : `${names.slice(0, 2).join(", ")} +${names.length - 2}`;
}

/**
 * Abschliessen-Knopf eines bereiten Schritts in der Instanz-Sicht, passend zur Rolle.
 *
 * * An eine Person gebunden und zustaendig (oder Schritt ohne Bearbeiterregel):
 *   „Abschliessen“.
 * * Gebunden, aber nicht zustaendig: kein Knopf, sondern ein Hinweis -- der Kern
 *   lehnte den Abschluss ohnehin ab (409).
 * * Nicht gebunden (Modellierer/Administrator) bei einem Schritt mit
 *   Bearbeiterregel: „Als Aufsicht abschliessen“. Der Kern verlangt dann eine
 *   Begruendung und protokolliert den Eingriff; bei aktiver Lizenzierung lehnt er
 *   ihn ab. Test-Instanzen sind davon ausgenommen (normales „Abschliessen“).
 *
 * Der Client entscheidet nichts endgueltig -- er waehlt nur die passende Form.
 *
 * Sonderfall **Regel ohne Zustaendige**: Traegt
 * der Schritt eine Bearbeiterregel, loest sie aber gerade niemanden auf -- etwa
 * eine Vier-Augen-Regel, deren Vorschritt per Aufsichtseingriff ohne Bearbeiter
 * erledigt wurde --, dann stand hier bisher das gruene "Abschliessen", als waere
 * alles in Ordnung. Jetzt heisst es auch dort "Als Aufsicht abschliessen"; einer
 * gebundenen Person wird kein Knopf angeboten, den der Kern mit 409 abweisen
 * wuerde.
 *
 * @param {object} inst die Instanz
 * @param {string} nid Knoten-ID
 * @param {object} node der Knoten
 * @param {string[]|undefined} eligible zustaendige Agenten (undefined = unbekannt)
 * @param {object} [schema] Schema der Instanz (fuer die Bearbeiterregel)
 * @returns {HTMLElement}
 */
/**
 * Schritte, deren Bearbeiterregel sich auf die Person bezieht, die ``nodeId``
 * erledigt (auswaehlend oder ausschliessend, auch verschachtelt).
 *
 * Nur fuer die Anzeige: Ein Aufsichtsabschluss ohne Bearbeiter laesst bei
 * solchen Schritten keine Person zurueck, und der Kern lehnt ihn ab
 * (``SUP.performer-needed`` bzw. ``SUP.four-eyes``). Der Client bietet den
 * Knopf deshalb gesperrt mit Erklaerung an; entscheiden tut weiter der Kern.
 *
 * @param {object} [schema] Schema der Instanz (mit ``staff_rules``)
 * @param {string} nodeId der Schritt
 * @returns {string[]} Namen der betroffenen Schritte (leer: nichts dagegen)
 */
function stepsDependingOnPerformer(schema, nodeId) {
  return Object.entries(((schema || {}).staff_rules) || {})
    .filter(([nid, rule]) => nid !== nodeId && ruleRefersToPerformerOf(rule, nodeId))
    .map(([nid]) => {
      const n = ((schema || {}).nodes || idMap())[nid];
      return n && n.label ? n.label : nid;
    });
}

/**
 * Knopf „Als Aufsicht abschliessen“ -- gesperrt mit Erklaerung, wenn ein
 * anderer Schritt die Person dieses Schritts braucht (Vier-Augen-Prinzip
 * bzw. „Bearbeiter von …“; ``blockedButton``: fokussierbar, Grund per
 * ``aria-describedby``). Sonst wie bisher.
 *
 * @param {string} nid Knoten-ID
 * @param {object} node der Knoten
 * @param {object} [schema] Schema der Instanz
 * @param {string} title Erklaerung des freien Knopfs
 * @param {object} inst der Vorgang, dem der Knopf gilt
 * @returns {HTMLElement}
 */
function supervisionCompleteButton(nid, node, schema, title, inst) {
  const dependants = stepsDependingOnPerformer(schema, nid);
  if (dependants.length) {
    const names = dependants.map((n) => "„" + n + "“").join(", ");
    return blockedButton("btn small", "Als Aufsicht abschließen",
      `Als Aufsicht nicht möglich: ${names} richtet sich nach der Person, die diesen Schritt erledigt (etwa Vier-Augen-Prinzip). Den Schritt bitte eine zuständige Person erledigen lassen.`);
  }
  return el("button", { class: "btn small", title,
    onClick: () => completeActivity(nid, node, inst) }, "Als Aufsicht abschließen");
}

function completionActionFor(inst, nid, node, eligible, schema) {
  // Abschliessen (auch als Aufsicht) erlaubt der Kern nur Bearbeitern,
  // Modellierern und Administratoren. Ein Leser bekam die Knoepfe trotzdem
  // und scheiterte erst nach dem Ausfuellen der Maske mit 403.
  if (!hasRole("operator", "modeler", "admin")) return null;
  const me = state.principal && state.principal.agent_id;
  const staffed = eligible && eligible.length > 0;
  const ruled = !!((schema || {}).staff_rules || idMap())[nid];
  if (me && staffed && !eligible.includes(me)) {
    return el("span", { class: "tag muted" }, "nicht deine Aufgabe");
  }
  if (ruled && !staffed && !inst.is_test) {
    if (me) return el("span", { class: "tag muted" }, "nur per Aufsicht abschlie\u00DFbar");
    return supervisionCompleteButton(nid, node, schema,
      "Die Bearbeiterregel dieses Schritts findet aktuell niemanden \u2013 der Abschluss wird als Aufsichtseingriff mit Begr\u00FCndung protokolliert", inst);
  }
  if (!me && staffed && !inst.is_test) {
    return supervisionCompleteButton(nid, node, schema,
      "Du bist keinem Bearbeiter zugeordnet – der Abschluss wird als Aufsichtseingriff mit Begründung protokolliert", inst);
  }
  return el("button", { class: "btn small green", onClick: () => completeActivity(nid, node, inst) }, "Abschlie\u00DFen");
}

/**
 * Oeffnet den Abschluss-Dialog eines Schritts -- mit dem Modell seines
 * Vorgangs (``ensureInstanceModel``). Laesst es sich nicht laden, erscheint
 * der Grund als Meldung statt eines Dialogs.
 *
 * Der Vorgang kommt vom gezeichneten Detail, nicht aus der Auswahl: Die kann
 * schon weiter sein, solange der naechste Vorgang laedt.
 *
 * @param {string} nodeId der Schritt
 * @param {?object} node sein Knoten (fuer die Beschriftung)
 * @param {object} [inst] der Vorgang, zu dem der Schritt gehoert (Standard:
 *   der geladene)
 * @returns {Promise<void>}
 */
async function completeActivity(nodeId, node, inst = state.instance) {
  let schema;
  try { schema = await ensureInstanceModel(inst); }
  catch (err) { toastError(err); return; }
  await promptComplete(schema, inst.id, nodeId, node ? nodeCaption(node) : nodeId, null,
    () => reloadInstance(inst.id), inst.data_values);
}

// Instanzdaten direkt eingeben/aendern – ohne eine Aktivitaet abzuschliessen.
// Angeboten werden alle INSTANCE-Datenelemente des Schemas (EXTERNAL-Elemente
// werden zur Laufzeit ueber Connectoren aufgeloest und daher nicht abgefragt).
//
// Wer was aendern darf, entscheidet allein der Kern: ein Bearbeiter
// nur die Werte seines eigenen offenen Schritts (sonst 403 mit Erklaerung),
// Modellierer/Admin alles Uebrige als Aufsichtseingriff mit Begruendung. Der
// Client kennt die Regel nicht; er reagiert auf die 422 ``REQ.reason-required``
// (``what`` ``data-correction``) mit der Frage nach der Begruendung und sendet
// erneut. Die Felder kommen aus
// derselben Widget-Factory wie die Aufgabenmaske (``maskControl`` +
// ``fallbackWidget``) -- frueher wandelte der Dialog Ja/Nein-Freitext selbst
// und still in ``false``.
function openInstanceDataForm(schema, inst) {
  const elems = Object.values(schema.data_elements || {}).filter((e) => e.source !== "EXTERNAL");
  if (!elems.length) { toast("info", "Keine Instanz-Datenelemente definiert."); return; }
  const inputs = idMap();
  const body = el("div", { class: "form-grid" });
  elems.forEach((elem) => {
    const cur = (inst.data_values || idMap())[elem.id];
    const { control, read } = maskControl(elem, fallbackWidget(elem), null, cur);
    inputs[elem.id] = { read, cur };
    body.appendChild(el("label", { class: "field" }, elem.name, control));
  });
  const submit = async (values, reason) => {
    try {
      const payload = { values };
      if (reason) payload.reason = reason;
      await api.put(`/instances/${inst.id}/data`, payload);
      toast("ok", "Instanzdaten gespeichert");
      await loadInstance(inst.id);
      render();
    } catch (err) {
      if (isSupervisionRequired(err)) { askDataCorrectionReason((text) => submit(values, text)); return false; }
      toastError(err); return false;
    }
  };
  openModal("Instanzdaten eingeben", body, async () => {
    const values = idMap();
    for (const [eid, { read, cur }] of Object.entries(inputs)) {
      const val = read();
      if (val === undefined || val === cur) continue;
      values[eid] = val;
    }
    if (!Object.keys(values).length) { toast("info", "Keine ge\u00E4nderten Werte."); return; }
    return submit(values, null);
  }, "Speichern");
}

/**
 * Fragt die Begruendung einer Datenkorrektur ab (Aufsichtseingriff):
 * Die Werte gehoeren zu keinem Schritt, den der Login gerade bearbeitet. Die
 * Begruendung steht danach im Audit-Verlauf neben altem und neuem Wert.
 * @param {(reason: string) => Promise<unknown>} onConfirm sendet erneut mit Begruendung
 */
function askDataCorrectionReason(onConfirm) {
  const reason = el("textarea", { rows: "3", placeholder: "z. B. Tippfehler im Antrag, R\u00FCcksprache mit der Antragstellerin" });
  const body = el("div", { class: "form-grid" },
    el("div", { class: "card-hint" },
      "Diese Werte geh\u00F6ren zu keinem Schritt, den du gerade bearbeitest. Die \u00C4nderung wird als Aufsichtseingriff mit altem und neuem Wert und deiner Begr\u00FCndung im Audit-Verlauf festgehalten."),
    el("label", { class: "field" }, "Begr\u00FCndung *", reason));
  openModal("Daten korrigieren", body, async () => {
    const text = reason.value.trim();
    if (!text) { toast("err", "Bitte eine Begr\u00FCndung angeben"); return false; }
    return onConfirm(text);
  }, "Korrektur speichern");
}

// Schliesst einen Schritt ueber seine Eingabemaske ab.
//
// ``dataValues`` sind die aktuellen Instanzdaten (``ProcessInstance.data_values``)
// und belegen jedes Feld vor, dessen Element schon einen Wert traegt. Das ist fuer
// datenreiche Prozesse wesentlich und nicht bloss Komfort: Ein Nur-Lese-Feld ist
// per Definition die *Entscheidungsgrundlage* des Schritts (der Auftragswert bei
// der Freigabe, der Rechnungsbetrag beim Zahlungsabgleich) -- ohne Vorbelegung
// bliebe es leer und der Schritt waere fachlich nicht entscheidbar. Auch
// Schreibfelder starten mit dem bisherigen Wert, damit eine Uebernahme aus einem
// Vor- oder Elternprozess nur bestaetigt statt abgetippt werden muss.
/**
 * Begruendungspflichten, die ein Aufsichtseingriff sind (``params.what`` von
 * ``REQ.reason-required``): Abschluss ohne Bearbeiter, Abschluss eines
 * automatischen Schritts von Hand, Datenkorrektur ausserhalb des eigenen
 * Schritts. „Problem melden“ (``fail``) und der Ad-hoc-Anlass (``adhoc``)
 * fragen ihre Begruendung schon im eigenen Dialog ab.
 */
const SUPERVISION_REASON_DUTIES = new Set(["supervision", "automatic", "data-correction"]);

/**
 * Ist die Ablehnung die Aufforderung zum Aufsichtseingriff?
 * Erkennt die 422-Antwort des Kerns am Code ``REQ.reason-required`` und an
 * ``params.what`` -- nie am Wortlaut der Meldung, der sich aendern darf.
 * @param {{status?: number, detail?: unknown}} err abgefangener Request-Fehler
 * @returns {boolean} true nur fuer die drei Aufsichts-Pflichten
 *   (:data:`SUPERVISION_REASON_DUTIES`); false fuer jede andere Ablehnung,
 *   auch fuer einen blossen Text.
 */
/**
 * Lehnt der Kern einen Aufsichtsabschluss grundsaetzlich ab (unabhaengig von
 * Eingaben oder Begruendung)? ``422`` mit ``SUP.four-eyes`` oder
 * ``SUP.performer-needed``.
 * @param {object} err Fehler aus ``api``
 * @returns {boolean}
 */
function isSupervisionRefused(err) {
  const d = err && err.status === 422 ? err.detail : null;
  return !!d && typeof d === "object"
    && (d.code === "SUP.four-eyes" || d.code === "SUP.performer-needed");
}

function isSupervisionRequired(err) {
  const d = err && err.status === 422 ? err.detail : null;
  return !!d && typeof d === "object" && d.code === "REQ.reason-required"
    && SUPERVISION_REASON_DUTIES.has((d.params || {}).what);
}

/**
 * Erklaertext des Begruendungsdialogs fuer einen Aufsichtseingriff.
 *
 * Kommt aus dem Meldungskatalog (``REQ.reason-required`` mit ``what``), damit
 * der Dialog denselben Anlass nennt wie jede andere Anzeige dieser Ablehnung:
 * ``supervision`` -- der Login ist keinem Bearbeiter zugeordnet;
 * ``automatic`` -- ein automatischer Schritt wird von Hand abgeschlossen (die
 * Person kann dabei sehr wohl einem Bearbeiter zugeordnet sein).
 *
 * @param {string} [what] ``params.what`` der Ablehnung; fehlt es oder ist es
 *   unbekannt, liefert der Katalog seinen allgemeinen Text.
 * @returns {string} der Satz fuer den Dialog.
 */
function supervisionReasonText(what) {
  return findingText({ code: "REQ.reason-required", params: { what } });
}

/**
 * Fragt die Pflichtbegruendung eines Aufsichtseingriffs ab. Der Dialog erklaert
 * den Anlass (``supervisionReasonText``: kein Bearbeiter hinter dem Login bzw.
 * automatischer Schritt von Hand) und dass die Angabe im Verlauf steht.
 *
 * Bestimmt ein spaeterer Schritt seinen Bearbeiter aus der Person, die diesen
 * hier erledigt (Vier-Augen-Prinzip), lehnt der Kern den Abschluss eines
 * Schritts mit Bearbeiterregel schon vor der Frage nach der Begruendung ab
 * (``SUP.performer-needed``; schliesst die Regel die Person nur aus,
 * ``SUP.four-eyes``; je Katalogtext) -- der Dialog erscheint dann nicht.
 * Dasselbe gilt fuer den Abschluss eines automatischen Schritts von Hand ohne
 * Person hinter dem Login. Die Warnung unten bleibt fuer Test-Instanzen, die der
 * Kern davon ausnimmt.
 *
 * @param {string} label Bezeichnung des Schritts
 * @param {(reason: string) => Promise<unknown>} onConfirm sendet den Abschluss mit Begruendung
 * @param {object} [schema] Schema der Instanz (fuer die Folgewirkungs-Warnung)
 * @param {string} [nodeId] Knoten-ID des Schritts
 * @param {string} [what] ``params.what`` der Ablehnung (``supervision`` oder
 *   ``automatic``); bestimmt den Erklaertext.
 */
function askSupervisionReason(label, onConfirm, schema, nodeId, what) {
  const reason = el("textarea", { rows: "3", placeholder: "z. B. Bearbeiterin krank, Frist l\u00E4uft ab" });
  const dependants = stepsDependingOnPerformer(schema, nodeId);
  const body = el("div", { class: "form-grid" },
    el("div", { class: "card-hint" }, supervisionReasonText(what)),
    dependants.length
      ? el("div", { class: "warn-banner" },
          "\u26A0 Achtung: " + (dependants.length === 1 ? "Der Schritt " : "Die Schritte ")
          + dependants.map((n) => "\u201E" + n + "\u201C").join(", ")
          + (dependants.length === 1 ? " bestimmt" : " bestimmen")
          + " den Bearbeiter aus der Person, die diesen Schritt erledigt. Nach einem Aufsichtseingriff gibt es diese Person nicht \u2013 dort ist dann niemand zust\u00E4ndig, und auch das geht nur per Aufsicht weiter.")
      : null,
    el("label", { class: "field" }, "Begr\u00FCndung *", reason));
  openModal(`Aufsichtseingriff: ${label}`, body, async () => {
    const text = reason.value.trim();
    if (!text) { toast("err", "Bitte eine Begr\u00FCndung angeben"); return false; }
    return onConfirm(text);
  }, "Trotzdem abschlie\u00DFen");
}

/**
 * Anordnung einer Eingabemaske: Gruppen mit Ueberschrift, 1-3 Spalten.
 *
 * EINE Funktion fuer die Vorschau im Designer und die echte Aufgabenmaske,
 * damit beide gleich aussehen. Gruppen erscheinen in der Reihenfolge ihres
 * ersten Felds; Felder ohne Gruppe stehen ohne Ueberschrift an ihrer Stelle.
 * Am Smartphone ist die Maske immer einspaltig (CSS ``.mask-cols``).
 *
 * @param {{group?: string, node: HTMLElement}[]} items Felder in Maskenreihenfolge
 * @param {number} columns Spaltenzahl (1-3)
 * @returns {HTMLElement}
 */
function maskLayout(items, columns) {
  const wrap = el("div", { class: "mask-layout" });
  const cols = Math.min(3, Math.max(1, Number(columns) || 1));
  const sections = [];
  const byGroup = idMap();
  items.forEach((it) => {
    const key = (it.group || "").trim();
    if (!(key in byGroup)) { byGroup[key] = []; sections.push(key); }
    byGroup[key].push(it.node);
  });
  sections.forEach((key) => {
    if (key) wrap.appendChild(el("div", { class: "mask-group" }, key));
    wrap.appendChild(el("div", { class: "mask-cols", style: `grid-template-columns: repeat(${cols}, minmax(0, 1fr))` },
      ...byGroup[key]));
  });
  return wrap;
}

async function promptComplete(schema, instanceId, nodeId, label, agentId, onDone, dataValues) {
  // Bevorzugt die gestaltete Eingabemaske dieses Schritts; sonst generische
  // Felder fuer die Pflicht-Schreibvariablen.
  const form = (schema.forms || idMap())[nodeId];
  const values = dataValues || {};
  const inputs = idMap();
  const body = el("div", { class: "form-grid" });
  if (form) {
    if (form.title) body.appendChild(el("div", { class: "mask-title" }, form.title));
    body.appendChild(maskLayout(form.fields.map((f) => {
      const elem = schema.data_elements[f.element_id];
      const writable = f.mode === "WRITE" || f.mode === "READ_WRITE";
      const { control, read } = maskControl(elem, f.widget, f.options, values[f.element_id]);
      // Pruefregeln auch als HTML-Attribute (Tastatur, Browserhinweis).
      if (f.min_value != null) control.setAttribute("min", String(f.min_value));
      if (f.max_value != null) control.setAttribute("max", String(f.max_value));
      if (f.max_length != null) control.setAttribute("maxlength", String(f.max_length));
      const wrap = el("label", { class: "field" },
        f.label + (showsRequiredMark(f) && writable ? " *" : ""), control,
        f.help_text ? el("span", { class: "field-help" }, f.help_text) : null);
      if (!writable) {
        control.setAttribute("disabled", "disabled");
        // Nur-Lese-Zahlen wie ueberall anzeigen (Betrag „1.500,00“): ein
        // Zahlenfeld zeigte den Rohwert „1500“.
        const v = values[f.element_id];
        if (elem && isNumericType(elem.data_type) && typeof v === "number" && "value" in control) {
          control.setAttribute("type", "text");
          control.value = formatValue(elem, v);
        }
      } else inputs[f.element_id] = { read, elem, label: f.label, required: f.required !== false, field: f, wrap };
      return { group: f.group, node: wrap };
    }), form.columns || 1));
  } else {
    // Was der Schritt nur liest, steht als Nur-Lese-Zeile darueber: Wer
    // „Freigabe pruefen“ ohne Maske erledigte, sah den Betrag nicht, den er
    // freigab. Lesen-und-Schreiben erscheint unten als vorbelegtes Feld.
    const readOnly = readOnlyValues(schema, nodeId, values);
    if (readOnly) body.appendChild(readOnly);
    const writes = (schema.data_accesses || []).filter((a) => a.node_id === nodeId && (a.mode === "WRITE" || a.mode === "READ_WRITE"));
    writes.forEach((a) => {
      const elem = schema.data_elements[a.element_id];
      const { control, read } = maskControl(elem, fallbackWidget(elem), null, values[a.element_id]);
      const wrap = el("label", { class: "field" }, (elem ? elem.name : a.element_id) + ` (${elem ? typeName(elem.data_type) : "?"})`, control);
      inputs[a.element_id] = { read, elem, label: elem ? elem.name : a.element_id, required: true, wrap };
      body.appendChild(wrap);
    });
  }
  const doComplete = async () => {
    const data = idMap();
    // Ein leer gelassenes Pflichtfeld wird hier abgefangen statt vom Kern: der
    // fehlende Wert faellt sonst erst spaeter auf -- an einer XOR-Verzweigung
    // oder einer Folgeprozess-Bedingung, die ihn braucht -- und zwar als
    // Laufzeitfehler an einem *anderen* Schritt. Das Modell erklaert die
    // Pflicht bereits (FormField.required), also halten wir sie auch ein.
    const missing = [];
    const invalid = [];
    for (const [eid, { read, label: fieldLabel, required, field, wrap }] of Object.entries(inputs)) {
      const val = read();
      if (val === undefined) {
        // Pflichtfehler am Feld zeigen, nicht nur in der Meldung.
        markField(wrap, required ? "Pflichtfeld" : null);
        if (required) missing.push(fieldLabel);
        continue;
      }
      const problem = field ? fieldRuleProblem(field, val) : null;
      markField(wrap, problem);
      if (problem) { invalid.push(`${fieldLabel}: ${problem}`); continue; }
      // Kein Umwandeln hier: ``read()`` hat schon typisiert, was eindeutig ist
      // (``coerceTypedInput``); der Rest geht roh an den Kern und kommt als
      // D3-Meldung zurueck.
      data[eid] = val;
    }
    if (missing.length) {
      toast("err", "Bitte alle Pflichtfelder ausfüllen", missing);
      return false;
    }
    if (invalid.length) {
      toast("err", "Bitte die markierten Eingaben pr\u00FCfen", invalid);
      return false;
    }
    return submitCompletion(data, null);
  };
  // Sendet den Abschluss. Der Kern entscheidet, ob ein Aufsichtseingriff
  // vorliegt (Login ohne Agentenbindung an einem Schritt mit Bearbeiterregel) und
  // verlangt dann eine Begruendung -- der Client kennt diese Regel nicht, er
  // reagiert nur auf die Ablehnung und fragt nach (keine Korrektheitslogik hier).
  const submitCompletion = async (data, supervisionReason) => {
    try {
      const payload = { node_id: nodeId, data };
      if (agentId) payload.agent_id = agentId;
      if (supervisionReason) payload.supervision_reason = supervisionReason;
      await api.post(`/instances/${instanceId}/complete`, payload);
      toast("ok", "Schritt abgeschlossen");
      if (onDone) await onDone();
    } catch (err) {
      // ``what`` (Anlass) ist gesetzt: isSupervisionRequired prueft es.
      if (isSupervisionRequired(err)) { askSupervisionReason(label, (reason) => submitCompletion(data, reason), schema, nodeId, err.detail.params.what); return false; }
      toastError(err);
      // Ein Aufsichtseingriff, den der Kern grundsaetzlich ablehnt
      // (``SUP.four-eyes``/``SUP.performer-needed``): Keine Eingabe aendert
      // daran etwas -- der Dialog schliesst, statt hinter der Meldung offen
      // zu bleiben.
      if (isSupervisionRefused(err)) return true;
      // 409: Der Schritt ist ueberholt (meist schon von jemand anderem
      // erledigt) -- die Liste hinter dem Dialog sofort nachladen.
      refreshAfterConflict(err);
      return false;
    }
  };
  // Ohne Maske und ohne Werte schloss ein einziger Klick den Schritt ab --
  // unumkehrbar und leicht versehentlich. Jetzt fragt ein kurzer Dialog nach;
  // der Fokus liegt auf „Abschliessen“, Enter bestaetigt.
  if (!form && !body.children.length) {
    body.appendChild(el("p", null,
      `\u201E${label}\u201C ist erledigt? Der Schritt hat keine Eingaben; abgeschlossen geht es mit dem n\u00E4chsten Schritt weiter.`));
  }
  openModal(`Abschlie\u00DFen: ${label}`, body, doComplete, "Abschlie\u00DFen");
}

/**
 * Nur-Lese-Anzeige der Werte, die ein Schritt ohne Maske liest.
 *
 * Ein Schritt mit gestalteter Maske zeigt Lesefelder selbst (deaktiviert); ohne
 * Maske gab es bisher nur die Schreibfelder -- eine Freigabe geschah blind.
 * Reine Anzeige, keine Logik: welche Werte ein Schritt liest, sagt die
 * Datenbindung des Modells.
 * @param {object} schema wirksames Schema der Instanz
 * @param {string} nodeId der abzuschliessende Schritt
 * @param {Record<string, *>} values aktuelle Vorgangsdaten
 * @returns {HTMLElement|null} Liste „Name: Wert“ oder null ohne Lesezugriffe
 */
function readOnlyValues(schema, nodeId, values) {
  const reads = (schema.data_accesses || []).filter((a) => a.node_id === nodeId && a.mode === "READ");
  if (!reads.length) return null;
  return el("dl", { class: "read-values" },
    ...reads.flatMap((a) => {
      const elem = (schema.data_elements || idMap())[a.element_id];
      return [
        el("dt", null, elem ? elem.name : a.element_id),
        el("dd", null, formatValue(elem, values[a.element_id])),
      ];
    }));
}

