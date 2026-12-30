const CARD_TYPE = "enphase-live-power";
const CARD_NAME = "Enphase Live Power";
const DOMAIN = "enphase_ev";
const READINGS = {
  solar_w: {
    sensor: "current_production_power", icon: "white-balance-sunny",
    role: "supply", label: "producing",
  },
  home_w: {
    sensor: "site_consumption_power", icon: "home-outline",
    role: "load", label: "consuming",
  },
  grid_w: {
    sensor: "site_grid_power", icon: "transmission-tower",
    directions: { supply: "importing", load: "exporting" },
  },
  battery_w: {
    sensor: "site_battery_power", icon: "battery-outline",
    directions: { supply: "discharging", load: "charging" },
  },
};
const READING_KEYS = [...Object.keys(READINGS), "battery_charge_pct"];
const LIVE_POWER_SOURCES = new Set(["live_status", "local_gateway"]);
const FRAME_SOURCES = new Set([...LIVE_POWER_SOURCES, "mqtt_sample"]);
const FRAME_TIMESTAMP = "live_status_received_at_utc";
const PHASES = ["l1", "l2", "l3"];
const PHASE_FIELDS = {
  grid_w: "W", charger_w: "W", voltage_v: "V", current_a: "A",
};

function phaseValue(phases, phase, field) {
  const value = phases?.[phase]?.[field];
  return Number.isFinite(value) ? value : undefined;
}

function phaseAvailable(phases, phase) {
  return Object.keys(PHASE_FIELDS).some((field) => phaseValue(phases, phase, field) !== undefined);
}

function phaseTableRow(field) {
  return `<tr data-field="${field}"><th scope="row"></th>
    ${PHASES.map((phase) => `<td data-phase="${phase}"></td>`).join("")}</tr>`;
}

function entityNameKey(platform, entity) {
  return `component.${DOMAIN}.entity.${platform}.${entity}.name`;
}

function isLivePowerSwitch(state) {
  return state?.entity_id.startsWith("switch.") && state.attributes.power_entities != null;
}

function contextState(hass, entityId) {
  const state = hass.states[entityId];
  return state && !["unknown", "unavailable"].includes(state.state) ? state : undefined;
}

function setText(node, value) {
  const text = value ?? "";
  if (node.textContent !== text) node.textContent = text;
}

function icon(name, className = "") {
  return `<ha-icon class="${className}" icon="mdi:${name}" aria-hidden="true"></ha-icon>`;
}

function makeReading(key) {
  return `<div class="reading ${key}" data-key="${key}">
    <span class="label sr-only"></span>
    ${icon(READINGS[key].icon, "ring")}
    <strong class="amount"><span class="value">—</span><span class="unit"></span></strong>
    <span class="directions stack">
      ${READINGS[key].directions ? `
        <span class="reserve-positive" aria-hidden="true"></span>
        <span class="reserve-negative" aria-hidden="true"></span>
        <span class="reserve-idle" aria-hidden="true"></span>` : ""}
      <span class="direction"></span>
    </span>
  </div>`;
}

function makeRoute(source) {
  const arrow = icon("menu-right");
  return `<div class="route ${source}" hidden>
    ${source === "solar" ? '<div class="north path"></div>' : ""}
    <div class="west path">${source === "grid" ? "" : arrow}</div>
    <div class="east path">${arrow}</div>
    <div class="south path">${source === "battery" ? "" : arrow}</div>
    <span class="dot to-home"></span>
    ${source !== "grid" ? '<span class="dot to-grid"></span>' : ""}
    ${source !== "battery" ? '<span class="dot to-battery"></span>' : ""}
  </div>`;
}

const CARD_CONTENT = `
  <style>
    :host { display: block; min-width: 0; }
    ha-card {
      display: block; padding: 16px; container-type: inline-size;
      color: var(--primary-text-color); overflow-wrap: anywhere;
      font: 14px/1.3 var(--primary-font-family, Roboto, sans-serif);
      font-variant-numeric: tabular-nums;
      --muted: var(--secondary-text-color);
      --solar: #00b5d7; --home: #fc741c; --battery: #78c62d;
      --grid: var(--secondary-text-color); --line: 1px solid var(--divider-color);
    }
    [hidden] { display: none !important; }
    .sr-only {
      position: absolute; width: 1px; height: 1px; overflow: hidden;
      clip-path: inset(50%); white-space: nowrap;
    }
    ha-icon { flex: none; --mdc-icon-size: 18px; }
    header, .session, .session > span, .pair, .pair > div, .charger {
      display: flex; align-items: center; gap: 8px;
    }
    header { justify-content: space-between; }
    h2 { margin: 0; font-size: 21px; line-height: 1.2; font-weight: 650; }
    .session { flex-wrap: wrap; margin-top: 6px; color: var(--muted); gap: 5px 10px; }
    .session > span + span { padding-inline-start: 10px; border-inline-start: var(--line); }
    .status::before {
      content: ""; flex: none; width: 9px; height: 9px; border-radius: 50%;
      background: var(--muted);
    }
    ha-card[data-source="local_gateway"] .status::before, ha-card[data-source="live_status"] .status::before { background: var(--success-color, #00af69); }
    .mode[data-grid="on_grid"] ha-icon { color: var(--battery); }
    /* Reserve the same space for labels, numbers and temporary placeholders. */
    .stack { display: grid; }
    .stack > * { grid-area: 1 / 1; }
    .stack > [aria-hidden] { visibility: hidden; }
    .timer ha-icon, .profile ha-icon { color: var(--solar); }
    button {
      font: inherit; font-size: 16px; font-weight: 600;
      color: var(--primary-text-color); background: transparent;
      border: var(--line); padding: 8px 15px; min-height: 44px;
      border-radius: 12px; cursor: pointer; flex: none; max-width: 35%;
    }
    button:hover:enabled { background: var(--secondary-background-color); }
    button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
    button:disabled { opacity: .55; cursor: default; }
    .feedback { margin: 10px 0 0; color: var(--error-color); }
    .pair { gap: 0; margin: 16px 0 0; }
    .pair > div { flex: 1; min-width: 0; }
    .pair > div + div:not([hidden]) { border-inline-start: var(--line); padding-inline-start: 12px; }
    .pair > div:first-child { padding-inline-end: 10px; }
    .pair ha-icon, .charger ha-icon { --mdc-icon-size: 29px; }
    .summary { padding: 8px 12px; border: var(--line); border-radius: 6px; margin-top: 12px; }
    .summary .battery_charge_pct { flex: .7; }
    .summary .label { display: block; font-size: 12px; color: var(--muted); text-transform: uppercase; }
    .summary .value { font-size: 16px; font-weight: 500; }
    .battery_charge_pct ha-icon { color: var(--battery); }
    .profile { position: relative; }
    .profile:has(select:not([hidden])) { min-height: 44px; }
    .profile:has(select:enabled):hover { background: var(--secondary-background-color); }
    .profile:has(select:focus-visible) { outline: 2px solid var(--primary-color); outline-offset: 3px; }
    .profile select {
      position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0;
      cursor: pointer; font: inherit; font-size: 16px;
    }
    .profile select:disabled { cursor: default; }
    .profile .chevron { margin-inline-start: auto; --mdc-icon-size: 20px; }
    .profile .effective, .profile .request { display: block; color: var(--muted); font-size: 12px; }
    .profile .request[data-status="failed"], .profile .request[data-status="unconfirmed"] {
      color: var(--error-color);
    }
    .profile .value { color: color-mix(in srgb, var(--solar) 73%, var(--primary-text-color)); }
    .flow {
      --size: clamp(43px, 14cqi, 56px);
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
      max-width: 470px; margin: 14px auto 0; direction: ltr;
    }
    .reading { text-align: center; min-width: 0; }
    .flow[data-standalone="true"] { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
    .flow[data-standalone="true"] .grid_w { grid-area: 1 / 1; }
    .flow[data-standalone="true"] .evse_w { grid-area: 1 / 2; color: var(--home); }
    .flow[data-standalone="true"] .junction { display: none; }
    .phase-panel { border-top: var(--line); padding-top: 12px; margin-top: 12px; }
    .phase-panel select {
      width: 100%; box-sizing: border-box; padding: 8px; min-height: 44px;
      border: var(--line); border-radius: 8px; font: inherit;
      color: var(--primary-text-color); background: var(--card-background-color, var(--primary-background-color));
    }
    .phase-panel select:focus-visible { outline: 2px solid var(--primary-color); }
    .phase-panel table { width: 100%; border-collapse: collapse; margin-top: 9px; font-size: 13px; }
    .phase-panel th, .phase-panel td { padding: 6px 3px; border-bottom: var(--line); }
    .phase-panel th { font-weight: 500; text-align: start; color: var(--muted); }
    .phase-panel td, .phase-panel thead th:not(:first-child) { text-align: end; white-space: nowrap; }
    @container (max-width: 310px) {
      .phase-panel table { font-size: 11px; }
      .phase-panel th, .phase-panel td { padding: 5px 1px; }
    }
    .solar_w { grid-area: 1 / 2; color: var(--solar); padding-bottom: 5px; }
    .grid_w { grid-area: 2 / 1; color: var(--grid); }
    .home_w { grid-area: 2 / 3; color: var(--home); }
    .battery_w { grid-area: 3 / 2; color: var(--battery); }
    .ring {
      display: grid; place-items: center; width: var(--size); height: var(--size);
      box-sizing: border-box; margin: auto; border: 2px solid; border-radius: 50%;
      --mdc-icon-size: calc(var(--size) * .66);
    }
    .battery_w .ring { transform: rotate(90deg); }
    .reading .amount, .charger .power {
      display: block; font-size: clamp(17px, 5.2cqi, 21px); line-height: 1.12;
      font-weight: 650; color: color-mix(in srgb, currentColor 83%, var(--primary-text-color));
    }
    .reading .amount { margin-top: 3px; }
    .unit { font-size: .78em; font-weight: 500; }
    .directions { font-size: 14px; line-height: 1.2; color: var(--muted); }

    /* Each supply owns a continuous path to the active loads. Separate lanes
       keep its colour and arrow visible when two or three supplies are live. */
    .junction { grid-area: 2 / 2; position: relative; --axis: calc(var(--size) / 2); }
    .route {
      position: absolute; inset: 0; --x: 50%; --y: var(--axis);
      --gap: calc(var(--axis) + 10px - 50%);
    }
    .solar { color: var(--solar); --approach: -1; --from-y: -2px; }
    .battery { color: var(--battery); --approach: 1; --from-y: calc(100% - 5px); }
    .grid {
      color: black;
      filter: drop-shadow(0 0 1px white) drop-shadow(0 0 1px white);
    }
    [data-parallel="true"] .solar { --y: calc(var(--axis) - 9px); }
    [data-parallel="true"] .battery { --y: calc(var(--axis) + 9px); }
    [data-parallel="true"][data-loads~="battery"] .grid { --x: calc(50% - 5px); }
    [data-parallel="true"][data-loads~="battery"] .solar { --x: calc(50% + 5px); }
    .path { display: none; position: absolute; }
    .path ha-icon { position: absolute; display: grid; place-items: center; --mdc-icon-size: 23px; }
    .solar .north, .grid .west, .battery .south,
    [data-loads~="home"] .east, [data-loads~="grid"] .west, [data-loads~="battery"] .south {
      display: block;
    }
    .west, .east { top: var(--y); border-top: 2px solid; }
    .west { left: var(--gap); right: calc(100% - var(--x)); transform: rotate(180deg); }
    .east { left: var(--x); right: var(--gap); }
    .west ha-icon, .east ha-icon { right: -10px; top: -12.5px; }
    .north, .south { left: calc(var(--x) - 1px); border-left: 2px solid; }
    .north { top: -2px; bottom: calc(100% - var(--y) - 2px); }
    .south { top: var(--y); bottom: 5px; }
    .south ha-icon { bottom: -10px; left: -12.5px; transform: rotate(90deg); }
    [data-loads="home"] .solar .north {
      width: 14px; border-bottom: 2px solid; border-bottom-left-radius: 12px;
    }
    [data-loads="home"] .battery .south {
      width: 14px; border-top: 2px solid; border-top-left-radius: 12px;
    }
    [data-loads="home"] .route:not(.grid) .east { left: calc(var(--x) + 14px); }
    [data-loads="home"] .to-home { --curve: 1; }
    /* Keep one animation clock per source. Changing the bend or revealing
       another branch must not restart a dot on its way to the house. */
    .dot {
      position: absolute; visibility: hidden; width: 7px; height: 7px;
      background: currentColor; border-radius: 50%;
      transform: translate(-50%, -50%); pointer-events: none;
    }
    .to-home { --to-x: calc(100% - var(--gap)); --to-y: calc(var(--y) + 1px); }
    .to-grid { --to-x: var(--gap); --to-y: calc(var(--y) + 1px); }
    .to-battery { --to-x: var(--x); --to-y: calc(100% - 5px); }
    @media (prefers-reduced-motion: no-preference) {
      .dot { animation: vertical-flow 2.4s linear infinite; }
      .grid .dot { animation-name: grid-flow; }
      [data-loads~="home"] .to-home, [data-loads~="grid"] .to-grid,
      [data-loads~="battery"] .to-battery { visibility: visible; }
    }
    @keyframes grid-flow {
      0% { left: var(--gap); top: calc(var(--y) + 1px); opacity: 0; }
      8%, 90% { opacity: 1; }
      50% { left: var(--x); top: calc(var(--y) + 1px); }
      100% { left: var(--to-x); top: var(--to-y); opacity: 0; }
    }
    @keyframes vertical-flow {
      0% { left: var(--x); top: var(--from-y); opacity: 0; }
      8%, 90% { opacity: 1; }
      30% { left: var(--x); top: calc(var(--y) + 1px + 11px * var(--approach)); }
      38% {
        left: calc(var(--x) + 3px * var(--curve, 0));
        top: calc(var(--y) + 1px + 3px * var(--approach));
      }
      46% { left: calc(var(--x) + 11px * var(--curve, 0)); top: calc(var(--y) + 1px); }
      100% { left: var(--to-x); top: var(--to-y); opacity: 0; }
    }
    .match, .charger, footer { border-top: var(--line); margin: 12px 0 0; padding-top: 11px; }
    .match .setting { flex: .85; }
    .match ha-icon {
      color: var(--battery); border: 1px solid var(--divider-color);
      border-radius: 50%; --mdc-icon-size: 25px;
    }
    .match .label, .connection, footer { color: var(--muted); }
    .match strong { display: block; font-size: 15px; }
    .setting strong { color: color-mix(in srgb, var(--home) 80%, var(--primary-text-color)); }
    .charger { color: var(--home); }
    .charger .name { color: var(--primary-text-color); font-size: 16px; font-weight: 600; }
    .connection .idle { visibility: hidden; }
    .connection[data-idle="true"] .idle { visibility: visible; }
    /* Reserve the longer watt format so a sample cannot rewrap the connection. */
    .charger .power {
      flex: none; min-width: 4.5em; text-align: end; margin-inline-start: auto;
      padding-inline-start: 12px; border-inline-start: var(--line);
    }
    footer { font-size: 13px; }
    @container (max-width: 340px) {
      h2 { font-size: 18px; }
      button { font-size: 14px; padding: 6px 10px; }
      .session, .directions, .match, .connection { font-size: 13px; }
      .session { column-gap: 6px; }
      .session > span + span { padding-inline-start: 6px; }
      .session > span { gap: 4px; }
      .summary { padding: 9px 6px; }
      .summary .value, .match strong, .charger .name { font-size: 14px; }
      .pair ha-icon { --mdc-icon-size: 23px; }
    }
    @container (max-width: 380px) {
      .summary .battery_charge_pct { flex: .55; }
    }
    @container (max-width: 310px) {
      .summary { display: grid; gap: 8px; }
      .summary > div + div:not([hidden]) { border: none; padding: 0; }
    }
    @container (max-width: 265px) {
      header { flex-wrap: wrap; }
      button { max-width: 100%; }
      .pair { display: grid; gap: 8px; }
      .charger { display: grid; grid-template-columns: auto minmax(0, 1fr); }
      .charger .power { grid-column: 2; margin: 0; min-width: 0; text-align: start; }
      .pair > div + div:not([hidden]), .charger .power { border: none; padding: 0; }
      .flow { --size: 36px; }
      .reading .amount { font-size: clamp(12px, 6cqi, 15px); }
      .reading .unit { display: block; }
      .directions { font-size: 12px; }
    }
    @container (max-width: 200px) {
      .solar_w, .battery_w { grid-column: 1 / -1; }
      /* Leave room beside the charging arrow. */
      .grid_w .directions { margin: 0 calc(16px - 50%) 0 -8px; }
      .home_w .directions { margin: 0 -8px 0 calc(16px - 50%); }
    }
  </style>
  <ha-card>
    <header>
      <div>
        <h2 id="title">${CARD_NAME}</h2>
        <div class="session">
          <span class="status" role="status"></span>
          <span class="mode" hidden>${icon("check-circle-outline")}
            <span class="stack"><span class="reserve-grid" aria-hidden="true"></span><span class="current"></span></span>
          </span>
          <span class="timer" hidden>${icon("clock-outline")}<span role="timer"></span></span>
        </div>
      </div>
      <button type="button" id="toggle" aria-labelledby="toggle title" disabled></button>
    </header>
    <p class="feedback" role="alert" hidden></p>
    <div class="summary pair" hidden>
      <div class="battery_charge_pct" data-key="battery_charge_pct">
        ${icon("battery-outline")}<div><span class="label"></span><strong class="value">—</strong></div>
      </div>
      <div class="profile" hidden>
        ${icon("cog")}<div>
          <span class="label" id="profile-label"></span>
          <strong class="value"></strong>
          <span class="effective" id="profile-effective"></span>
          <span class="request" id="profile-status" role="status"></span>
        </div>
        ${icon("chevron-down", "chevron")}
        <select aria-labelledby="profile-label" aria-describedby="profile-effective profile-status" hidden disabled></select>
      </div>
    </div>
    <div class="flow" hidden>
      ${makeReading("solar_w")}${makeReading("grid_w")}${makeReading("home_w")}${makeReading("battery_w")}
      <div class="reading evse_w" hidden>
        <span class="label sr-only"></span>
        ${icon("car-electric-outline", "ring")}
        <strong class="amount"><span class="value">—</span><span class="unit"></span></strong>
        <span class="directions"></span>
      </div>
      <div class="junction" aria-hidden="true">
        ${makeRoute("solar")}${makeRoute("grid")}${makeRoute("battery")}
      </div>
    </div>
    <div class="phase-panel" hidden>
      <label class="sr-only" for="phase-select"></label>
      <select id="phase-select">
        <option value="agg"></option>
        ${PHASES.map((phase) => `<option value="${phase}">${phase.toUpperCase()}</option>`).join("")}
      </select>
      <table>
        <thead><tr><th scope="col"></th>
          ${PHASES.map((phase) => `<th scope="col" data-phase="${phase}">${phase.toUpperCase()}</th>`).join("")}
        </tr></thead>
        <tbody>${Object.keys(PHASE_FIELDS).map(phaseTableRow).join("")}</tbody>
      </table>
    </div>
    <div class="match pair" hidden>
      <div class="setting">${icon("equal")}<div>
        <span class="label"></span>
        <div class="stack"><strong></strong>
          <strong class="reserve-enabled" aria-hidden="true"></strong>
          <strong class="reserve-disabled" aria-hidden="true"></strong>
        </div>
      </div></div>
      <div class="counts"><div>
        <span class="label"></span>
        <div class="stack"><strong></strong><strong class="reserve-count" aria-hidden="true"></strong></div>
      </div></div>
    </div>
    <div class="chargers" hidden></div>
    <footer hidden><time></time></footer>
  </ha-card>
`;

class EnphaseLivePowerCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [{
        name: "entity",
        required: true,
        selector: { entity: { filter: [{ domain: "switch", integration: DOMAIN }] } },
      }],
      computeLabel: (_schema, localize) =>
        localize?.(entityNameKey("switch", "live_power")) || undefined,
    };
  }

  static getStubConfig(hass) {
    const candidates = Object.values(hass.states).filter(isLivePowerSwitch);
    return candidates.length === 1 ? { entity: candidates[0].entity_id } : {};
  }

  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = CARD_CONTENT;
    const root = this.shadowRoot;
    this.card = root.querySelector("ha-card");
    this.heading = root.querySelector("h2");
    this.status = root.querySelector(".status");
    this.countdown = root.querySelector(".timer");
    this.mode = root.querySelector(".mode");
    this.summary = root.querySelector(".summary");
    this.profile = root.querySelector(".profile");
    this.profileSelect = this.profile.querySelector("select");
    this.profileSelect.addEventListener("change", () => this.changeProfile());
    this.powerMatchRow = root.querySelector(".match");
    this.button = root.querySelector("button");
    this.feedback = root.querySelector(".feedback");
    this.flow = root.querySelector(".flow");
    this.evseReading = root.querySelector(".evse_w");
    this.phasePanel = root.querySelector(".phase-panel");
    this.phaseSelect = this.phasePanel.querySelector("select");
    this.phaseView = "agg";
    this.phaseSelect.addEventListener("change", () => {
      this.phaseView = this.phaseSelect.value;
      this.render();
    });
    this.junction = root.querySelector(".junction");
    this.routes = {
      solar: root.querySelector(".route.solar"),
      grid: root.querySelector(".route.grid"),
      battery: root.querySelector(".route.battery"),
    };
    this.chargers = root.querySelector(".chargers");
    this.footer = root.querySelector("footer");
    this.sampleTime = this.footer.querySelector("time");
    this.readings = Object.fromEntries(READING_KEYS.map((key) =>
      [key, root.querySelector(`[data-key="${key}"]`)]
    ));
    this.button.addEventListener("click", () => this.toggleLivePower());
  }

  connectedCallback() {
    this.timer = window.setInterval(() => this.renderCountdown(), 1000);
  }

  disconnectedCallback() {
    window.clearInterval(this.timer);
  }

  setConfig(config) {
    if (config.entity !== this.config?.entity) {
      this.clearReadings();
      this.pending = undefined;
      this.toggleError = false;
    }
    this.config = config;
    this.render();
  }

  set hass(hass) {
    this.homeAssistant = hass;
    const language = hass.language ?? hass.locale?.language;
    if (language !== this.translationLanguage || !this.kilowattFormatter) {
      this.kilowattFormatter = new Intl.NumberFormat(language, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
      this.integerFormatter = new Intl.NumberFormat(language, { maximumFractionDigits: 0 });
      this.phaseFormatter = new Intl.NumberFormat(language, { maximumFractionDigits: 1 });
      this.translationLanguage = language;
      this.commonLocalize = undefined;
      this.entityLocalize = undefined;
      this.translationRequest = undefined;
    }
    if (!this.translationRequest && hass.connection?.connected !== false) {
      const request = Promise.all([
        hass.loadBackendTranslation("common", [DOMAIN]),
        hass.loadBackendTranslation("entity", [DOMAIN]),
      ]);
      this.translationRequest = request;
      request.then(([commonLocalize, entityLocalize]) => {
        if (request !== this.translationRequest) return;
        this.commonLocalize = commonLocalize;
        this.entityLocalize = entityLocalize;
        this.render();
      }).catch(() => {
        if (request !== this.translationRequest) return;
        // Retry on a later Home Assistant update if the connection was interrupted.
        this.translationRequest = undefined;
        this.render();
      });
    }
    this.render();
  }

  text(key, values) {
    const path = `component.${DOMAIN}.common.live_power_card_${key}`;
    return this.commonLocalize?.(path, values) ||
      this.homeAssistant.localize(path, values);
  }

  entityName(platform, entity) {
    return this.entityText(entityNameKey(platform, entity));
  }

  entityText(path) {
    return this.entityLocalize?.(path) || this.homeAssistant.localize(path);
  }

  resetProfile(entityId) {
    this.profileEntity = entityId;
    this.profileRequest = undefined;
    this.failedProfileState = undefined;
  }

  clearReadings() {
    this.resetProfile();
    this.profileSelect.disabled = true;
    this.displaySource = undefined;
    this.mode.hidden = this.profile.hidden = this.powerMatchRow.hidden = true;
    this.renderPaths({});
    this.resetPhaseView();
    this.evseReading.hidden = true;
    this.flow.dataset.standalone = "false";
    this.chargers.hidden = true;
    this.footer.hidden = true;
    this.readings.battery_charge_pct.querySelector("ha-icon").setAttribute("icon", "mdi:battery-outline");
    for (const [key, reading] of Object.entries(this.readings)) {
      setText(reading.querySelector(".value"), "—");
      reading.title = "";
      if (READINGS[key]) setText(reading.querySelector(".unit"), "");
      if (READINGS[key]?.directions) setText(reading.querySelector(".direction"), "");
    }
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  getCardSize() {
    return 12;
  }

  render() {
    const hass = this.homeAssistant;
    if (!hass || !this.config) return;
    const switchName = this.entityName("switch", "live_power");
    setText(this.heading, switchName ? `Enphase ${switchName}` : CARD_NAME);
    const entityId = this.config.entity;
    const state = hass.states[entityId];
    const valid = isLivePowerSwitch(state);
    const unavailable = ["unavailable", "unknown"].includes(state?.state);
    const on = valid && state.state === "on";
    const action = this.text(on ? "stop" : "start");
    this.button.disabled = !valid || unavailable || Boolean(this.pending) || !action;
    this.button.setAttribute("aria-pressed", String(on));
    this.button.title = action ?? "";
    setText(this.button, this.text(on ? "stop_short" : "start_short") || action);
    this.feedback.hidden = !this.toggleError;
    setText(this.feedback, this.toggleError ? this.text("toggle_failed") : "");
    this.endsAt = on ? Date.parse(state.attributes.session_ends_at) : NaN;
    this.renderCountdown();
    this.summary.hidden = this.flow.hidden = !valid;
    if (!valid) {
      this.clearReadings();
      // Home Assistant omits the switch's reading attributes when unavailable.
      const entry = hass.entities?.[entityId];
      if (unavailable && entityId.startsWith("switch.") &&
          entry?.platform === DOMAIN && entry.translation_key === "live_power") {
        this.renderStatus("unavailable");
        return;
      }
      if (switchName) this.renderStatus("select_switch", { switch_name: switchName });
      return;
    }

    setText(this.profile.querySelector(".label"), this.text("profile"));
    setText(this.readings.battery_charge_pct.querySelector(".label"), this.text("charge"));
    for (const [key, { sensor, label, directions }] of Object.entries(READINGS)) {
      const node = this.readings[key];
      setText(node.querySelector(".label"), this.entityName("sensor", sensor));
      if (directions) {
        setText(node.querySelector(".reserve-idle"), this.text("idle"));
        setText(node.querySelector(".reserve-positive"), this.text(directions.supply));
        setText(node.querySelector(".reserve-negative"), this.text(directions.load));
      } else {
        setText(node.querySelector(".direction"), this.text(label));
      }
    }
    const source = state.attributes.source ?? "polling";
    const entitiesByKey = state.attributes.power_entities;
    const states = Object.fromEntries(READING_KEYS
      .filter((key) => entitiesByKey[key])
      .map((key) => [key, hass.states[entitiesByKey[key]]]));
    for (const key of READING_KEYS) this.readings[key].hidden = !entitiesByKey[key];
    const readings = Object.values(states);
    const stamp = (entitiesByKey.solar_w ? states.solar_w : states.grid_w)?.attributes[FRAME_TIMESTAMP];
    const synchronized = source === "polling"
      ? !readings.some((reading) => FRAME_SOURCES.has(reading?.attributes.source) &&
          reading.attributes[FRAME_TIMESTAMP])
      : stamp && readings.every((reading) => reading?.attributes.source === source &&
          reading.attributes[FRAME_TIMESTAMP] === stamp);
    const standalone = state.attributes.data_source === "standalone_evse";
    if (synchronized) this.displaySource = source;
    else if (standalone) this.displaySource = undefined;
    const connecting = !this.displaySource || (on && !LIVE_POWER_SOURCES.has(this.displaySource));
    this.renderStatus(unavailable ? "unavailable" : connecting ? "connecting" : this.displaySource);
    const entities = state.attributes.context_entities ?? {};
    if (synchronized) {
      const frameStamp = source === "polling" ? undefined : stamp;
      this.renderSiteReadings(hass, states, frameStamp);
      this.renderContext(hass, entities, states.battery_charge_pct, frameStamp);
    }
    // Profile controls update independently of the synchronized power meters.
    this.renderProfile(hass, entities, unavailable);
    this.summary.hidden = !entitiesByKey.battery_charge_pct && this.profile.hidden;
    this.renderStandalone(hass, state, states.grid_w, entities, standalone);
    this.renderChargers(hass, entities, standalone);
  }

  resetPhaseView() {
    this.phaseView = "agg";
    this.phaseSelect.value = "agg";
    this.phasePanel.hidden = true;
  }

  renderStandalone(hass, state, grid, entities, standalone) {
    this.flow.dataset.standalone = String(standalone);
    this.evseReading.hidden = !standalone;
    if (!standalone) {
      this.resetPhaseView();
      return;
    }
    const source = state.attributes.source ?? "polling";
    const live = state.state === "on" && source === "live_status";
    const stamp = grid?.attributes[FRAME_TIMESTAMP];
    const connected = hass.connection?.connected !== false;
    // An unknown aggregate can still carry a valid, coherent v2 live frame.
    // The backend owns frame expiry; do not combine phases with a separate sample.
    const liveFrame = live && connected && grid && grid.state !== "unavailable" &&
      grid.attributes.source === "live_status" && Number.isFinite(Date.parse(stamp))
      ? grid : undefined;
    const validGrid = connected && grid && !["unknown", "unavailable"].includes(grid.state);
    const currentGrid = validGrid && (live
      ? liveFrame === grid
      : !["live_status", "mqtt_sample"].includes(grid.attributes.source)) ? grid : undefined;
    const phases = liveFrame?.attributes.phase_measurements;
    const available = PHASES.filter((phase) => phaseAvailable(phases, phase));
    if (!available.length) this.resetPhaseView();
    else {
      this.phasePanel.hidden = false;
      setText(this.phasePanel.querySelector("label"), this.text("phase_view"));
      setText(this.phaseSelect.querySelector('[value="agg"]'), this.text("total"));
      for (const phase of PHASES) {
        this.phaseSelect.querySelector(`[value="${phase}"]`).disabled = !available.includes(phase);
      }
      if (!available.includes(this.phaseView)) this.phaseView = "agg";
      this.phaseSelect.value = this.phaseView;
      this.renderPhaseTable(phases);
    }
    if (!liveFrame) this.footer.hidden = true;
    const selected = this.phaseView;
    const chargerIds = entities.charger_power ?? [];
    const power = chargerIds.length === 1 ? contextState(hass, chargerIds[0]) : undefined;
    const currentPower = power && connected && (live
      ? liveFrame && power.attributes.source === "live_status" && power.attributes.sampled_at_utc === stamp
      : !["live_status", "mqtt_sample"].includes(power.attributes.source)) ? power : undefined;
    const phaseReading = (field) => {
      const value = phaseValue(phases, selected, field);
      return value === undefined ? undefined : {
        ...liveFrame, state: String(value), attributes: { unit_of_measurement: "W" },
      };
    };
    const gridNode = this.readings.grid_w;
    const gridValue = this.renderPower(gridNode, selected === "agg" ? currentGrid : phaseReading("grid_w"), true);
    setText(gridNode.querySelector(".direction"), Number.isFinite(gridValue)
      ? this.text(gridValue > 0 ? "importing" : gridValue < 0 ? "exporting" : "idle") : "—");
    setText(this.evseReading.querySelector(".label"), this.text("charger_power"));
    setText(this.evseReading.querySelector(".directions"), this.text("charger_power"));
    this.renderPower(this.evseReading, selected === "agg" ? currentPower : phaseReading("charger_w"), true);
    // A standalone meter has no attributed home/PV/battery loads.
    this.renderPaths({});
  }

  renderPhaseTable(phases) {
    const labels = {
      grid_w: this.entityName("sensor", "site_grid_power"),
      charger_w: this.text("charger_power"),
      voltage_v: this.text("voltage"),
      current_a: this.text("current"),
    };
    const visible = (phase) => this.phaseView === "agg" || phase === this.phaseView;
    for (const phase of PHASES) {
      this.phasePanel.querySelector(`thead [data-phase="${phase}"]`).hidden = !visible(phase);
    }
    for (const [field, unit] of Object.entries(PHASE_FIELDS)) {
      const row = this.phasePanel.querySelector(`[data-field="${field}"]`);
      setText(row.querySelector("th"), labels[field]);
      for (const phase of PHASES) {
        const cell = row.querySelector(`[data-phase="${phase}"]`);
        cell.hidden = !visible(phase);
        const value = phaseValue(phases, phase, field);
        setText(cell, value === undefined ? "—" : `${this.phaseFormatter.format(value)} ${unit}`);
      }
    }
  }

  renderSiteReadings(hass, states, stamp) {
    const flows = {};
    for (const [key, reading] of Object.entries(states)) {
      const node = this.readings[key];
      if (key === "battery_charge_pct") {
        const value = Number(reading?.state);
        setText(node.querySelector(".value"), reading ? hass.formatEntityState(reading) : "—");
        const level = value >= 0 && value <= 100 ? Math.floor(value / 10) * 10 : 0;
        const suffix = level === 100 ? "" : level ? `-${level}` : "-outline";
        node.querySelector("ha-icon").setAttribute("icon", `mdi:battery${suffix}`);
        continue;
      }
      const value = this.renderPower(node, reading);
      if (READINGS[key].directions) {
        // Grid imports and battery discharges both have a positive sign.
        const role = value > 0 ? "supply" : value < 0 ? "load" : "idle";
        flows[key] = role;
        const label = Number.isNaN(value) ? "—" : this.text(READINGS[key].directions[role] ?? "idle");
        setText(node.querySelector(".direction"), label);
      } else if (value > 0) {
        flows[key] = READINGS[key].role;
      }
    }
    this.renderPaths(flows);
    const frameDate = stamp ? new Date(stamp) : null;
    this.footer.hidden = !frameDate || !Number.isFinite(frameDate.getTime());
    if (!this.footer.hidden) {
      this.sampleTime.dateTime = stamp;
      const time = frameDate.toLocaleTimeString(hass.locale?.language, {
        hour: "numeric", minute: "2-digit",
      });
      setText(this.sampleTime, this.text("updated_at", { time }));
    }
  }

  renderPower(node, reading, wattsBelowKw = false) {
    const value = Number(reading?.state);
    const raw = reading && this.homeAssistant.formatEntityState(reading);
    const unit = reading?.attributes.unit_of_measurement;
    const kw = unit === "W" ? value / 1000 : value;
    const supported = ["W", "kW"].includes(unit) && Number.isFinite(kw);
    // Standalone phase views need whole watts below 1 kW. Preserve the
    // gateway display threshold and its treatment of idle readings.
    const showWatts = wattsBelowKw ? Math.abs(kw) < 1 : kw !== 0 && Math.abs(kw) < 0.05;
    const watts = Math.abs(unit === "W" ? value : kw * 1000);
    const formatted = showWatts
      ? (watts > 0 && watts < 1 ? `<${this.integerFormatter.format(1)}` : this.integerFormatter.format(watts))
      : this.kilowattFormatter.format(Math.abs(kw));
    setText(node.querySelector(".value"), supported ? formatted : raw ?? "—");
    setText(node.querySelector(".unit"), supported ? (showWatts ? " W" : " kW") : "");
    // Home Assistant may retain fractional watts in the original state label.
    if (supported && showWatts && wattsBelowKw && watts >= 1) {
      node.title = `${this.integerFormatter.format(kw < 0 ? -watts : watts)} W`;
    } else if (supported && showWatts) node.title = `${formatted} W`;
    else if (supported && unit === "W") node.title = `${this.integerFormatter.format(value)} W`;
    else node.title = raw ?? "";
    return Number.isFinite(value) ? value : NaN;
  }

  renderPaths(flows) {
    const loads = ["home", "grid", "battery"].filter((key) => flows[`${key}_w`] === "load");
    const multiple = Object.values(flows).filter((role) => role === "supply").length > 1;
    this.junction.dataset.parallel = String(multiple);
    this.junction.dataset.loads = loads.join(" ");
    for (const [key, route] of Object.entries(this.routes)) {
      route.hidden = flows[`${key}_w`] !== "supply" || !loads.length;
    }
  }

  renderStatus(status, values) {
    this.card.dataset.source = this.displaySource ?? "polling";
    setText(this.status, this.text(status, values));
  }

  renderProfile(hass, entities, unavailable) {
    const select = this.profileSelect;
    const id = entities.system_profile_select;
    // A writable select can offer options before a current profile is known.
    const state = id?.startsWith("select.") ? hass.states[id] : undefined;
    const control = state?.state !== "unavailable" && state?.attributes.options?.length
      ? state : undefined;
    const effective = contextState(hass, entities.system_profile);
    const knownSelection = control?.state === "unknown" ? undefined : control;
    if (this.profileEntity !== control?.entity_id) this.resetProfile(control?.entity_id);
    const options = control?.attributes.options ?? [];
    let status = control?.attributes.control_update_status;
    if (this.profileRequest) status = "pending";
    else if (status !== "pending" && control && this.failedProfileState === control) status = "failed";
    select.hidden = !options.length;
    select.disabled = select.hidden || unavailable || status === "pending" ||
      hass.connection?.connected === false;
    this.profile.querySelector(".chevron").hidden = select.disabled;
    this.profile.hidden = !control && !effective;
    if (this.profile.hidden) return;
    const profile = knownSelection ?? effective;
    const selected = this.profileRequest?.option ?? (profile ? hass.formatEntityState(profile) : "—");
    setText(this.profile.querySelector(".value"), selected);
    const active = effective && hass.formatEntityState(effective);
    const activeKey = `component.${DOMAIN}.entity.sensor.system_profile_status.state_attributes.effective_profile.name`;
    const activeLabel = this.entityText(activeKey);
    setText(this.profile.querySelector(".effective"), active && active !== selected && activeLabel
      ? `${activeLabel} · ${active}` : "");
    const message = this.profile.querySelector(".request");
    message.dataset.status = status ?? "";
    const key = `component.${DOMAIN}.entity.select.system_profile.state_attributes.control_update_status.state.${status}`;
    setText(message, ["pending", "failed", "unconfirmed"].includes(status)
      ? this.entityText(key) : "");

    // Leave the native menu intact during frequent meter updates.
    if (select.children.length !== options.length ||
        options.some((option, i) => select.children[i].value !== option)) {
      select.replaceChildren(...options.map((option) => {
        const item = document.createElement("option");
        item.value = item.textContent = option;
        return item;
      }));
    }
    const value = this.profileRequest?.option ?? knownSelection?.state ?? "";
    if (control && select.value !== value) select.value = value;
  }

  async changeProfile() {
    const hass = this.homeAssistant;
    const entity = this.profileEntity;
    const control = hass.states[entity];
    const option = this.profileSelect.value;
    if (this.profileSelect.disabled || !control?.attributes.options?.includes(option) ||
        option === control.state) return;
    const request = { option };
    this.profileRequest = request;
    this.failedProfileState = undefined;
    this.render();
    try {
      await hass.callService("select", "select_option", { entity_id: entity, option });
    } catch {
      if (this.profileRequest === request) this.failedProfileState = this.homeAssistant.states[entity];
    } finally {
      if (this.profileRequest === request) {
        this.profileRequest = undefined;
        this.render();
      }
    }
  }

  renderContext(hass, entities, batteryCharge, stamp) {
    const localPower = this.displaySource === "local_gateway";
    const grid = contextState(hass, entities.grid_mode);
    this.mode.hidden = !grid;
    if (grid) {
      // Keep the slot during a late grid update without mixing frames.
      const gridStamp = grid.attributes[FRAME_TIMESTAMP];
      // Local meters and the MQTT relay have independent clocks.
      const pending = !localPower && gridStamp && gridStamp !== stamp;
      this.mode.dataset.grid = pending ? "" : grid.state;
      this.mode.querySelector("ha-icon").setAttribute("icon", pending ? "mdi:clock-outline"
        : grid.state === "on_grid" ? "mdi:check-circle-outline" : "mdi:transmission-tower-off");
      const label = hass.formatEntityState(grid);
      setText(this.mode.querySelector(".reserve-grid"), label);
      setText(this.mode.querySelector(".current"), pending ? "—" : label);
    }

    const powerMatch = stamp && batteryCharge?.attributes.power_match;
    // An optional PowerMatch message can drop out of an otherwise complete frame.
    // Preserve the row until polling resumes, without carrying over old readings.
    if (!stamp || !batteryCharge || localPower) this.powerMatchRow.hidden = true;
    if (powerMatch) this.powerMatchRow.hidden = false;
    if (!this.powerMatchRow.hidden) {
      setText(this.powerMatchRow.querySelector(".setting .label"), this.entityName("switch", "power_match"));
      setText(this.powerMatchRow.querySelector(".reserve-enabled"), this.text("enabled"));
      setText(this.powerMatchRow.querySelector(".reserve-disabled"), this.text("disabled"));
      setText(this.powerMatchRow.querySelector(".setting strong"), powerMatch
        ? this.text(powerMatch.enabled ? "enabled" : "disabled") : "—");
      setText(this.powerMatchRow.querySelector(".counts .label"), this.text("battery_microinverters"));
      const count = this.powerMatchRow.querySelector(".counts strong");
      if (powerMatch) {
        const total = this.integerFormatter.format(powerMatch.total_microinverters);
        setText(this.powerMatchRow.querySelector(".reserve-count"), this.text("active_count", { active: total, total }));
        setText(count, this.text("active_count", {
          active: this.integerFormatter.format(powerMatch.active_microinverters), total,
        }));
      } else {
        setText(count, "—");
      }
    }
  }

  renderChargers(hass, entities, standalone = false) {
    // Plug and power sensors can be disabled independently. Never pair by array index.
    const devices = new Map();
    for (const [key, ids] of Object.entries({
      plug: entities.charger_plugs, power: entities.charger_power,
    })) {
      for (const id of ids ?? []) {
        const reading = contextState(hass, id);
        if (!reading) continue;
        const deviceId = hass.entities?.[id]?.device_id;
        const device = hass.devices?.[deviceId];
        const entry = devices.get(deviceId) ?? {
          name: device?.name_by_user || device?.name || reading.attributes.friendly_name ||
            (key === "plug" ? this.entityName("binary_sensor", "plugged_in") : this.entityName("sensor", "power")),
        };
        entry[key] = reading;
        devices.set(deviceId || id, entry);
      }
    }
    this.chargers.hidden = !devices.size;
    while (this.chargers.children.length > devices.size) this.chargers.lastElementChild.remove();
    // Update existing rows in place so charger samples preserve scroll anchors.
    let index = 0;
    for (const { name, plug, power } of devices.values()) {
      let row = this.chargers.children[index++];
      if (!row) {
        row = document.createElement("div");
        row.className = "charger";
        row.innerHTML = `${icon("car-electric-outline")}
          <div><div class="name"></div><div class="connection"><span class="plug"></span><span class="idle"></span></div></div>
          <div class="power"><span class="value"></span><span class="unit"></span></div>`;
        this.chargers.append(row);
      }
      setText(row.querySelector(".name"), name);
      const connection = row.querySelector(".connection");
      setText(connection.querySelector(".plug"), plug ? hass.formatEntityState(plug) : "");
      const connected = plug?.state === "on";
      const meter = row.querySelector(".power");
      meter.hidden = !power || standalone;
      const value = this.renderPower(meter, power);
      // A newly seeded power estimate can be zero even during charging.
      connection.dataset.idle = String(connected && power?.attributes.actual_charging === false &&
        value === 0);
      setText(connection.querySelector(".idle"), connected && power ? ` · ${this.text("not_charging")}` : "");
    }
  }

  renderCountdown() {
    const seconds = Math.ceil((this.endsAt - Date.now()) / 1000);
    this.countdown.hidden = !Number.isFinite(seconds) || seconds <= 0;
    if (!this.countdown.hidden) {
      const remainder = String(seconds % 60).padStart(2, "0");
      setText(this.countdown.querySelector("span"), this.text("time_left", {
        duration: `${Math.floor(seconds / 60)}:${remainder}`,
      }));
    }
  }

  async toggleLivePower() {
    const hass = this.homeAssistant;
    const entity = this.config?.entity;
    const state = hass?.states[entity];
    if (!isLivePowerSwitch(state) || this.button.disabled) return;
    const request = {};
    this.pending = request;
    this.toggleError = false;
    this.render();
    try {
      await hass.callService("switch", state.state === "on" ? "turn_off" : "turn_on", {
        entity_id: entity,
      });
    } catch {
      if (this.pending === request) this.toggleError = true;
    } finally {
      if (this.pending === request) {
        this.pending = undefined;
        this.render();
      }
    }
  }
}

if (!customElements.get(CARD_TYPE)) {
  customElements.define(CARD_TYPE, EnphaseLivePowerCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TYPE,
    name: CARD_NAME,
  });
}
