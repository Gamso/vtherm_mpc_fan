/**
 * VTherm MPC Fan: widgets for the Versatile Thermostat dashboard (https://github.com/bontiv/vtherm_dashboard).
 *
 * The integration declares this module in Python (dashboard.py, `register_ui_plugin`) and serves it; the dashboard imports it and
 * hands the widgets `hass`, `thermostatId` (the VTherm config entry), `language` and `narrow`.
 *
 * Written as a plain ES module, without Lit or the dashboard SDK, so that the repository needs no JavaScript build: the plugin
 * registry is the page global `window.VThermUiPluginRegistry`, and `defineTranslations` below implements the translations contract
 * of the SDK (`english`, `catalogs`, `t`, `language`, `setLanguage`, `resolve`, `warnings`).
 *
 * Two widgets of the overview of a thermostat, shown only when the MPC Fan drives it (its climate entity has the `mpc_fan` attribute):
 * - the decision: the fan speed, the status and its reason, and 6 h of measured temperature against the 30 min prediction made
 *   30 min earlier, over a band of the fan speed;
 * - the learning: the learned dead time and the ladder of the effective slope of each speed, with where each value comes from.
 */

const PLUGIN_ID = "vtherm_mpc_fan";
const VTHERM_DOMAIN = "versatile_thermostat";
const WS_TYPE = "vtherm_mpc_fan/dashboard";
const HISTORY_HOURS = 6;
const PREDICTION_MINUTES = 30;
const CACHE_MS = 5 * 60 * 1000;

// ---------------------------------------------------------------------------------------------------------------------------------
// Translations
// ---------------------------------------------------------------------------------------------------------------------------------

const EN = {
  "decision.title": "MPC Fan",
  "decision.prediction": "In 30 min",
  "decision.confidence": "Confidence",
  "decision.no_history": "No history yet",
  "decision.conflict": "Standing down: {plugin} drives the fan",
  "decision.forced": "Forced until {time}",
  "legend.measured": "Measured",
  "legend.setpoint": "Setpoint",
  "legend.predicted": "Predicted 30 min earlier",
  "learning.title": "MPC Fan learning",
  "learning.dead_time": "Dead time:",
  "learning.dead_time_value": "{minutes} min ({events} responses)",
  "learning.dead_time_none": "not learned yet",
  "learning.progress": "Slope samples:",
  "learning.speed": "Speed",
  "learning.source": "Source",
  "learning.empty": "No profile for this mode",
  "learning.measured_minutes": "{minutes}/{required} min measured",
  "hvac.heat": "Heating",
  "hvac.cool": "Cooling",
  "source.learned": "Measured",
  "source.partial": "Measured, partial",
  "source.seeded": "Seeded",
  "source.seeded_blended": "Seeded + measures",
  "source.live_fallback_estimate": "Estimated",
  "status.Ready": "Optimizing",
  "status.Low confidence": "Low confidence",
  "status.Overshoot": "Overshoot",
  "status.Idle": "Unit idle",
  "status.Unavailable": "Unavailable",
  "status.Disturbed": "Paused",
  "status.Setpoint boost": "Setpoint boost",
  "status.Setpoint drop": "Setpoint drop",
  "status.Fixed": "Fixed speed",
  "status.Forced": "Forced",
  "status.Not ready": "Not ready",
  loading: "Loading…",
};

const FR = {
  "decision.prediction": "Dans 30 min",
  "decision.confidence": "Confiance",
  "decision.no_history": "Pas encore d'historique",
  "decision.conflict": "En retrait : {plugin} pilote le ventilateur",
  "decision.forced": "Forcée jusqu'à {time}",
  "legend.measured": "Mesurée",
  "legend.setpoint": "Consigne",
  "legend.predicted": "Prédite 30 min plus tôt",
  "learning.title": "Apprentissage MPC Fan",
  "learning.dead_time": "Temps mort :",
  "learning.dead_time_value": "{minutes} min ({events} réponses)",
  "learning.dead_time_none": "pas encore appris",
  "learning.progress": "Échantillons de pente :",
  "learning.speed": "Vitesse",
  "learning.source": "Origine",
  "learning.empty": "Aucun profil pour ce mode",
  "learning.measured_minutes": "{minutes}/{required} min mesurées",
  "hvac.heat": "Chauffage",
  "hvac.cool": "Climatisation",
  "source.learned": "Mesurée",
  "source.partial": "Mesurée, partielle",
  "source.seeded": "Initialisée",
  "source.seeded_blended": "Initialisée + mesures",
  "source.live_fallback_estimate": "Estimée",
  "status.Ready": "Optimisation",
  "status.Low confidence": "Confiance faible",
  "status.Overshoot": "Dépassement",
  "status.Idle": "Unité au repos",
  "status.Unavailable": "Indisponible",
  "status.Disturbed": "En pause",
  "status.Setpoint boost": "Relance de consigne",
  "status.Setpoint drop": "Baisse de consigne",
  "status.Fixed": "Vitesse fixe",
  "status.Forced": "Forcée",
  "status.Not ready": "Pas prêt",
  loading: "Chargement…",
};

/** The translations contract of the dashboard SDK, for catalogs given in full (no lazy loader). */
function defineTranslations(english, others) {
  const catalogs = new Map([["en", english]]);
  for (const [tag, catalog] of Object.entries(others)) catalogs.set(normalize(tag), catalog);
  const warnings = [];
  let current = "en";
  const resolve = (language, key, params = {}) => {
    for (const tag of languageChain(language)) {
      const message = catalogs.get(tag)?.[key];
      if (typeof message === "string") return message.replace(/\{(\w+)\}/g, (placeholder, name) => (params[name] === undefined ? placeholder : String(params[name])));
    }
    return key;
  };
  return {
    english,
    catalogs: others,
    t: (key, params) => resolve(current, key, params),
    get language() {
      return current;
    },
    async setLanguage(language) {
      current = language || "en";
    },
    resolve,
    get warnings() {
      return warnings;
    },
  };
}

function normalize(tag) {
  return String(tag || "en").toLowerCase().replace("_", "-");
}

function languageChain(language) {
  const tag = normalize(language);
  return [...new Set([tag, tag.split("-")[0], "en"])];
}

const translations = defineTranslations(EN, { fr: FR });
const t = (key, params) => translations.t(key, params);

// ---------------------------------------------------------------------------------------------------------------------------------
// Data
// ---------------------------------------------------------------------------------------------------------------------------------

/** The climate entity of a VTherm, found through the device that carries its config entry id (as the SDK's getEntryEntities). */
function climateOf(hass, entryId) {
  if (!hass?.devices || !hass?.entities || !entryId) return undefined;
  const device = Object.values(hass.devices).find((item) => (item.identifiers ?? []).some((pair) => pair[0] === VTHERM_DOMAIN && pair[1] === entryId));
  if (!device) return undefined;
  return Object.values(hass.entities).find((item) => item.device_id === device.id && item.entity_id.startsWith("climate."))?.entity_id;
}

function mpcOf(hass, climate) {
  const section = climate ? hass?.states?.[climate]?.attributes?.mpc_fan : undefined;
  return section && typeof section === "object" ? section : undefined;
}

/** Shown only for a thermostat that the MPC Fan drives. */
const drivenByMpc = ({ hass, thermostatId }) => mpcOf(hass, climateOf(hass, thermostatId)) !== undefined;

/** One fetch per climate entity, shared by both widgets and kept CACHE_MS: each history call reads the recorder's database. */
const cache = new Map();
const listeners = new Set();

function dataFor(hass, climate) {
  let entry = cache.get(climate);
  if (!entry || (!entry.pending && Date.now() - entry.fetchedAt > CACHE_MS)) {
    entry = { ...(entry ?? {}), pending: true, fetchedAt: Date.now() };
    cache.set(climate, entry);
    load(hass, climate)
      .then((data) => cache.set(climate, { ...data, pending: false, fetchedAt: Date.now() }))
      .catch((error) => {
        console.warn("[vtherm_mpc_fan] dashboard data", error);
        cache.set(climate, { ...cache.get(climate), pending: false, error: String(error?.message ?? error) });
      })
      .finally(() => listeners.forEach((notify) => notify()));
  }
  return entry;
}

async function load(hass, climate) {
  const snapshot = await hass.callWS({ type: WS_TYPE, entity_id: climate });
  const now = Date.now();
  const window = { start_time: new Date(now - HISTORY_HOURS * 3_600_000).toISOString(), end_time: new Date(now).toISOString() };
  const sensors = [snapshot.entities?.fan_mode, snapshot.entities?.mpc_predicted_temperature_30_min].filter(Boolean);
  const [climateRows, sensorRows] = await Promise.all([
    hass.callWS({ type: "history/history_during_period", ...window, entity_ids: [climate], minimal_response: false, no_attributes: false }),
    sensors.length === 0 ? {} : hass.callWS({ type: "history/history_during_period", ...window, entity_ids: sensors, minimal_response: true, no_attributes: true }),
  ]);
  const rows = climateRows[climate] ?? [];
  return {
    snapshot,
    temperature: attributeSeries(rows, "current_temperature"),
    setpoint: attributeSeries(rows, "temperature"),
    fan: stateSeries(sensorRows[snapshot.entities?.fan_mode] ?? []),
    predicted: numeric(stateSeries(sensorRows[snapshot.entities?.mpc_predicted_temperature_30_min] ?? [])).map((point) => ({ t: point.t + PREDICTION_MINUTES * 60_000, v: point.v })),
  };
}

/** Rows of the compact history format: `s` the state, `a` the attributes, `lu` the last update in seconds. */
function attributeSeries(rows, attribute) {
  let last;
  return rows.flatMap((row) => {
    if (row.a) last = row.a[attribute];
    const value = Number(last);
    return row.lu === undefined || last === undefined || last === null || !Number.isFinite(value) ? [] : [{ t: row.lu * 1000, v: value }];
  });
}

function stateSeries(rows) {
  return rows.flatMap((row) => (row.s === undefined || row.lu === undefined || row.s === "unavailable" || row.s === "unknown" ? [] : [{ t: row.lu * 1000, v: row.s }]));
}

function numeric(series) {
  return series.flatMap((point) => (Number.isFinite(Number(point.v)) ? [{ t: point.t, v: Number(point.v) }] : []));
}

// ---------------------------------------------------------------------------------------------------------------------------------
// Rendering helpers
// ---------------------------------------------------------------------------------------------------------------------------------

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}

function formatNumber(hass, value, digits = 1) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  return new Intl.NumberFormat(hass?.locale?.language ?? hass?.language ?? "en", { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(Number(value));
}

function formatTime(hass, epochMs) {
  return new Intl.DateTimeFormat(hass?.locale?.language ?? hass?.language ?? "en", { hour: "2-digit", minute: "2-digit" }).format(new Date(epochMs));
}

function statusText(status) {
  const key = `status.${status}`;
  return key in EN ? t(key) : String(status ?? "—");
}

const STYLES = `
  :host { display: block; min-width: 0; height: 100%; color: var(--primary-text-color); }
  section { display: flex; flex-direction: column; gap: 10px; box-sizing: border-box; height: 100%; padding: 16px; min-width: 0; }
  h3 { margin: 0; font-size: 1rem; font-weight: 600; line-height: 1.3; }
  .muted { color: var(--secondary-text-color); }
  .row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 14px; min-width: 0; }
  .value { font-size: 1.5rem; line-height: 1.15; }
  .chip { border: 1px solid var(--vtherm-border); border-radius: 999px; padding: 1px 10px; font-size: 0.85rem; background: var(--vtherm-surface-accent); }
  .reason { margin: 0; font-size: 0.85rem; color: var(--secondary-text-color); overflow-wrap: anywhere; }
  .warning { margin: 0; font-size: 0.85rem; color: var(--warning-color); }
  .legend { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 0.8rem; color: var(--secondary-text-color); }
  .legend i { display: inline-block; width: 16px; height: 0; vertical-align: middle; margin-right: 5px; border-top: 2px solid; }
  .chart { flex: 1; min-height: 150px; }
  svg { display: block; overflow: visible; }
  svg text { font-size: 10px; fill: var(--secondary-text-color); }
  svg text.band { fill: var(--primary-text-color); }
  table { width: 100%; border-collapse: collapse; font-size: 0.875rem; table-layout: fixed; }
  th { text-align: left; font-weight: 500; color: var(--secondary-text-color); padding: 2px 6px 4px 0; }
  td { padding: 3px 6px 3px 0; vertical-align: middle; }
  tr.current td { font-weight: 600; }
  .bar { height: 6px; border-radius: 3px; background: var(--vtherm-accent); min-width: 2px; }
  .bar.estimate { opacity: 0.35; }
  .num { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .badge { font-size: 0.75rem; color: var(--secondary-text-color); line-height: 1.2; }
  td.speed { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
`;

/** The base of both widgets: plain custom element, redrawn at most once per frame, only when what it shows changed. */
class MpcFanWidget extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = undefined;
    this._thermostatId = "";
    this._language = "";
    this._narrow = false;
    this._frame = 0;
    this._signature = "";
    this._notify = () => this._schedule();
  }

  set hass(value) {
    this._hass = value;
    this._schedule();
  }
  get hass() {
    return this._hass;
  }
  set thermostatId(value) {
    this._thermostatId = value;
    this._schedule();
  }
  get thermostatId() {
    return this._thermostatId;
  }
  set language(value) {
    this._language = value;
    this._schedule();
  }
  get language() {
    return this._language;
  }
  set narrow(value) {
    this._narrow = value;
    this._schedule();
  }
  get narrow() {
    return this._narrow;
  }

  connectedCallback() {
    listeners.add(this._notify);
    this._resize = new ResizeObserver(() => this._schedule());
    this._resize.observe(this);
    this._schedule();
  }

  disconnectedCallback() {
    listeners.delete(this._notify);
    this._resize?.disconnect();
  }

  _schedule() {
    if (this._frame) return;
    this._frame = requestAnimationFrame(() => {
      this._frame = 0;
      this._draw();
    });
  }

  _draw() {
    const climate = climateOf(this._hass, this._thermostatId);
    const mpc = mpcOf(this._hass, climate);
    const data = mpc ? dataFor(this._hass, climate) : undefined;
    const state = climate ? this._hass.states[climate] : undefined;
    const signature = JSON.stringify([translations.language, this.clientWidth, state?.last_updated, data?.fetchedAt, data?.pending, this.extraSignature(data)]);
    if (signature === this._signature) return;
    this._signature = signature;
    this.shadowRoot.innerHTML = `<style>${STYLES}</style><section>${mpc ? this.body(climate, state, mpc, data) : ""}</section>`;
  }

  extraSignature() {
    return "";
  }
}

// ---------------------------------------------------------------------------------------------------------------------------------
// Decision widget
// ---------------------------------------------------------------------------------------------------------------------------------

class MpcFanDecisionWidget extends MpcFanWidget {
  extraSignature(data) {
    const entities = data?.snapshot?.entities ?? {};
    return [entities.fan_mode, entities.mpc_predicted_temperature_30_min].map((id) => (id ? this._hass.states[id]?.state : ""));
  }

  body(climate, state, mpc, data) {
    const hass = this._hass;
    const fan = mpc.sent_fan_mode ?? state.attributes.fan_mode;
    const lines = [`<h3>${esc(t("decision.title"))}</h3>`];
    lines.push(`<div class="row">
      <span class="value">${esc(fan ?? "—")}</span>
      <span class="chip">${esc(statusText(mpc.mpc_status))}</span>
      <span class="muted">${esc(t("decision.prediction"))} ${esc(formatNumber(hass, mpc.mpc_predicted_temperature_30m))} °</span>
      <span class="muted">${esc(t("decision.confidence"))} ${esc(formatNumber(hass, mpc.mpc_confidence, 0))} %</span>
    </div>`);
    if (mpc.mpc_reason) lines.push(`<p class="reason">${esc(mpc.mpc_reason)}</p>`);
    if (mpc.conflicting_plugin) lines.push(`<p class="warning">${esc(t("decision.conflict", { plugin: mpc.conflicting_plugin }))}</p>`);
    if (mpc.forced_until) lines.push(`<p class="warning">${esc(t("decision.forced", { time: formatTime(hass, Number(mpc.forced_until) * 1000) }))}</p>`);
    lines.push(`<div class="legend">
      <span><i style="border-color: var(--vtherm-accent)"></i>${esc(t("legend.measured"))}</span>
      <span><i style="border-color: var(--secondary-text-color); border-top-style: dashed"></i>${esc(t("legend.setpoint"))}</span>
      <span><i style="border-color: var(--vtherm-accent-warm); border-top-style: dotted"></i>${esc(t("legend.predicted"))}</span>
    </div>`);
    lines.push(`<div class="chart">${data?.snapshot ? this.chart(climate, state, mpc, data) : `<p class="muted">${esc(data?.error ?? t("loading"))}</p>`}</div>`);
    return lines.join("");
  }

  chart(climate, state, mpc, data) {
    const hass = this._hass;
    const now = Date.now();
    const start = now - HISTORY_HOURS * 3_600_000;
    const end = now + PREDICTION_MINUTES * 60_000;
    const live = (series, value, at = now) => (value === undefined || value === null || !Number.isFinite(Number(value)) ? series : [...series, { t: at, v: Number(value) }]);
    const temperature = live(data.temperature, state.attributes.current_temperature);
    const setpoint = live(data.setpoint, state.attributes.temperature);
    const predicted = live(data.predicted, mpc.mpc_predicted_temperature_30m, end);
    const fanState = data.snapshot.entities?.fan_mode ? hass.states[data.snapshot.entities.fan_mode]?.state : undefined;
    const fan = fanState && fanState !== "unavailable" && fanState !== "unknown" ? [...data.fan, { t: now, v: fanState }] : data.fan;
    if (temperature.length < 2) return `<p class="muted">${esc(t("decision.no_history"))}</p>`;

    const width = Math.max(240, this.clientWidth - 32);
    const left = 34;
    const plotBottom = 124;
    const hourLabels = 137;
    const bandTop = 144;
    const bandBottom = 162;
    const height = 164;
    const values = [...temperature, ...setpoint, ...predicted].filter((point) => point.t >= start).map((point) => point.v);
    let low = Math.min(...values);
    let high = Math.max(...values);
    if (high - low < 1) {
      const middle = (high + low) / 2;
      low = middle - 0.5;
      high = middle + 0.5;
    }
    low -= 0.15;
    high += 0.15;
    const x = (time) => left + ((Math.max(start, Math.min(end, time)) - start) / (end - start)) * (width - left);
    const y = (value) => 6 + (1 - (value - low) / (high - low)) * (plotBottom - 6);
    const path = (series, step) => {
      const points = clip(series, start).filter((point) => point.t <= end);
      return points.map((point, index) => (index === 0 ? `M${x(point.t)},${y(point.v)}` : step ? `H${x(point.t)}V${y(point.v)}` : `L${x(point.t)},${y(point.v)}`)).join("") + (step && points.length ? `H${x(Math.min(now, end))}` : "");
    };

    const order = data.snapshot.fan_mode_order ?? [];
    const band = clip(fan, start)
      .map((point, index, all) => {
        const from = x(point.t);
        const to = x(index + 1 < all.length ? all[index + 1].t : now);
        const rank = Math.max(0, order.indexOf(point.v));
        const opacity = order.length > 1 ? 0.2 + (0.8 * rank) / (order.length - 1) : 0.6;
        const label = to - from > 46 ? `<text class="band" x="${(from + to) / 2}" y="${bandBottom - 5}" text-anchor="middle">${esc(point.v)}</text>` : "";
        return `<rect x="${from}" y="${bandTop}" width="${Math.max(0.5, to - from)}" height="${bandBottom - bandTop}" fill="var(--vtherm-accent)" fill-opacity="${opacity}"><title>${esc(point.v)} · ${esc(formatTime(hass, point.t))}</title></rect>${label}`;
      })
      .join("");

    const ticks = [low + 0.15, (low + high) / 2, high - 0.15]
      .map((value) => `<text x="${left - 6}" y="${y(value) + 3}" text-anchor="end">${esc(formatNumber(hass, value))}</text><line x1="${left}" x2="${width}" y1="${y(value)}" y2="${y(value)}" stroke="var(--vtherm-border)" stroke-width="0.5"/>`)
      .join("");
    const hours = [];
    for (let hour = Math.ceil(start / 3_600_000) * 3_600_000; hour <= now; hour += 3_600_000) {
      hours.push(`<text x="${x(hour)}" y="${hourLabels}" text-anchor="middle">${esc(formatTime(hass, hour))}</text>`);
    }
    return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(t("decision.title"))}">
      ${ticks}
      <line x1="${x(now)}" x2="${x(now)}" y1="0" y2="${bandBottom}" stroke="var(--vtherm-border)" stroke-dasharray="2 3"/>
      <path d="${path(setpoint, true)}" fill="none" stroke="var(--secondary-text-color)" stroke-width="1.2" stroke-dasharray="5 4"/>
      <path d="${path(predicted, false)}" fill="none" stroke="var(--vtherm-accent-warm)" stroke-width="1.5" stroke-dasharray="1.5 3" stroke-linecap="round"/>
      <path d="${path(temperature, false)}" fill="none" stroke="var(--vtherm-accent)" stroke-width="2" stroke-linejoin="round"/>
      ${band}
      ${hours.join("")}
    </svg>`;
  }
}

/** The points inside the window, plus the last one before it so that a step series starts at the left edge. */
function clip(series, start) {
  const before = series.filter((point) => point.t < start).at(-1);
  const inside = series.filter((point) => point.t >= start);
  return before ? [{ t: start, v: before.v }, ...inside] : inside;
}

// ---------------------------------------------------------------------------------------------------------------------------------
// Learning widget
// ---------------------------------------------------------------------------------------------------------------------------------

class MpcFanLearningWidget extends MpcFanWidget {
  body(climate, state, mpc, data) {
    const hass = this._hass;
    const lines = [`<h3>${esc(t("learning.title"))}</h3>`];
    const snapshot = data?.snapshot;
    if (!snapshot) return lines.join("") + `<p class="muted">${esc(data?.error ?? t("loading"))}</p>`;
    const modes = state.state === "heat" || state.state === "cool" ? [state.state] : ["heat", "cool"];
    for (const mode of modes) {
      const dead = snapshot.dead_time?.[mode];
      const deadText = dead && dead.events > 0 ? t("learning.dead_time_value", { minutes: formatNumber(hass, dead.minutes), events: dead.events }) : t("learning.dead_time_none");
      lines.push(`<div class="row"><strong>${esc(t(`hvac.${mode}`))}</strong><span class="muted">${esc(t("learning.dead_time"))} ${esc(deadText)}</span></div>`);
      lines.push(this.ladder(snapshot.profiles.filter((profile) => profile.hvac_mode === mode), mpc.sent_fan_mode));
    }
    lines.push(`<p class="reason">${esc(t("learning.progress"))} ${esc(snapshot.learning.samples)} (${esc(formatNumber(hass, snapshot.learning.progress, 0))} %)</p>`);
    return lines.join("");
  }

  ladder(profiles, current) {
    const hass = this._hass;
    if (profiles.length === 0) return `<p class="muted">${esc(t("learning.empty"))}</p>`;
    const top = Math.max(0.01, ...profiles.map((profile) => Math.abs(Number(profile.slope) || 0)));
    const rows = profiles
      .slice()
      .reverse()
      .map((profile) => {
        const slope = Number(profile.slope);
        const source = profile.value_source === "learned" && profile.partial ? "partial" : profile.value_source;
        const estimate = profile.value_source === "live_fallback_estimate";
        const hint = t("learning.measured_minutes", { minutes: formatNumber(hass, profile.measured_minutes, 0), required: profile.measured_minutes_required });
        return `<tr class="${profile.fan_mode === current ? "current" : ""}" title="${esc(hint)}">
          <td class="speed">${esc(profile.fan_mode)}</td>
          <td><div class="bar${estimate ? " estimate" : ""}" style="width: ${Number.isFinite(slope) ? (Math.abs(slope) / top) * 100 : 0}%"></div></td>
          <td class="num">${esc(formatNumber(hass, slope, 2))}</td>
          <td class="badge">${esc(t(`source.${source}`))}</td>
        </tr>`;
      })
      .join("");
    return `<table><colgroup><col style="width: 26%"><col style="width: 26%"><col style="width: 20%"><col style="width: 28%"></colgroup><thead><tr><th>${esc(t("learning.speed"))}</th><th></th><th class="num">°C/h</th><th>${esc(t("learning.source"))}</th></tr></thead><tbody>${rows}</tbody></table>`;
  }

  extraSignature(data) {
    return data?.snapshot ? data.snapshot.profiles.length : 0;
  }
}

// ---------------------------------------------------------------------------------------------------------------------------------
// Registration
// ---------------------------------------------------------------------------------------------------------------------------------

function define(tag, element) {
  if (customElements.get(tag) === undefined) customElements.define(tag, element);
}

define("vtherm-mpc-fan-decision", MpcFanDecisionWidget);
define("vtherm-mpc-fan-learning", MpcFanLearningWidget);

const registry = globalThis.VThermUiPluginRegistry;
if (registry === undefined) {
  console.warn("[vtherm_mpc_fan] The Versatile Thermostat dashboard is not loaded in this page: the widgets are not registered.");
} else {
  registry.register({
    id: PLUGIN_ID,
    translations,
    contributions: {
      thermostat_widget: [
        { id: "vtherm_mpc_fan.widget.decision", component: "vtherm-mpc-fan-decision", size: { columns: 2, rows: 2 }, placement: { after: "core.widget.history" }, on_missing: "last", visible: drivenByMpc },
        { id: "vtherm_mpc_fan.widget.learning", component: "vtherm-mpc-fan-learning", size: { columns: 1, rows: 2 }, placement: { after: "vtherm_mpc_fan.widget.decision" }, on_missing: "last", visible: drivenByMpc },
      ],
    },
  });
}
