const assert = require("node:assert/strict");
const { readFileSync, readdirSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const component = path.join(__dirname, "../../custom_components/enphase_ev");
const cardPath = path.join(component, "frontend/live-power-card.js");
const cardScript = readFileSync(cardPath, "utf8");
const translationPath = path.join(component, "translations");
const fields = ["solar_w", "home_w", "grid_w", "battery_w", "battery_charge_pct"];
const stamp = "2026-12-04T00:00:00+00:00";

class TestElement {
  constructor() {
    this.nodes = new Map();
    this.attributes = new Map();
    this.dataset = {};
    this.children = [];
    this.textContent = "";
  }

  attachShadow() {
    this.shadowRoot = new TestElement();
    return this.shadowRoot;
  }

  querySelector(selector) {
    if (!this.nodes.has(selector)) {
      this.nodes.set(selector, new TestElement());
    }
    return this.nodes.get(selector);
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
  }

  addEventListener(name, handler) {
    this[name] = handler;
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }

  append(...nodes) {
    for (const node of nodes) node.parent = this;
    this.children.push(...nodes);
  }

  get lastElementChild() {
    return this.children.at(-1);
  }

  remove() {
    this.parent.children = this.parent.children.filter((child) => child !== this);
  }
}

function createCard(window = {}) {
  const registry = new Map();
  runInNewContext(cardScript, {
    HTMLElement: TestElement,
    customElements: {
      get: (name) => registry.get(name),
      define: (name, Card) => registry.set(name, Card),
    },
    document: { createElement: () => new TestElement() },
    window,
  }, { filename: cardPath });
  return new (registry.get(window.customCards[0].type))();
}

function catalogFor(language) {
  return JSON.parse(readFileSync(path.join(translationPath, `${language}.json`), "utf8"));
}

function makeHass(states, options = {}) {
  const language = options.language ?? "en";
  const catalog = catalogFor(language);
  const requests = [];
  return {
    language,
    locale: { language },
    states,
    requests,
    formatEntityState: (state) => state.state,
    localize: () => "",
    callService: options.callService,
    async loadBackendTranslation(category, integrations) {
      requests.push([category, ...integrations]);
      return (key, values = {}) => {
        const parts = key.split(".").slice(2);
        const text = parts.reduce((node, part) => node?.[part], catalog);
        return text.replace(/\{(\w+)\}/g, (_match, name) => values[name]);
      };
    },
  };
}

function reading(site, field, value, source, receivedAt = stamp) {
  const entity_id = `sensor.${site}_${field}`;
  return {
    entity_id,
    state: String(value),
    attributes: source === "polling" ? {} : {
      source,
      live_status_received_at_utc: receivedAt,
    },
  };
}

function siteStates(site, values, source = "polling", on = false) {
  const readings = fields.map((field, index) => reading(site, field, values[index], source));
  const entity_id = `switch.${site}`;
  return {
    ...Object.fromEntries(readings.map((state) => [state.entity_id, state])),
    [entity_id]: {
      entity_id,
      state: on ? "on" : "off",
      attributes: {
        power_entities: Object.fromEntries(fields.map((field, index) => [
          field, readings[index].entity_id,
        ])),
        source,
      },
    },
  };
}

function liveSiteWatts(values) {
  const states = siteStates("site", values, "live_status", true);
  for (const field of fields.slice(0, 4)) {
    states[`sensor.site_${field}`].attributes.unit_of_measurement = "W";
  }
  return states;
}

function displayedValues(card) {
  return fields.map((key) => card.readings[key].querySelector(".value").textContent);
}

async function render(card, hass) {
  card.hass = hass;
  await card.translationRequest;
}

test("dashboard editor uses automatic height and only preselects an unambiguous site", () => {
  const card = createCard();
  const Card = card.constructor;
  const form = Card.getConfigForm();
  assert.equal(form.schema[0].selector.entity.filter[0].integration, "enphase_ev");
  assert.equal(form.computeLabel(null), undefined);
  assert.equal(form.computeLabel(null, (key) => key), "component.enphase_ev.entity.switch.live_power.name");
  const one = siteStates("one", [1, 2, 3, 4, 5]);
  const two = siteStates("two", [5, 4, 3, 2, 1]);
  assert.equal(Card.getStubConfig({ states: one }).entity, "switch.one");
  assert.equal(Card.getStubConfig({ states: { ...one, ...two } }).entity, undefined);
  assert.equal(card.getGridOptions().rows, "auto");
  assert.equal(card.getCardSize(), 12);
});

test("the session countdown stops updating when the card disconnects", async () => {
  let tick;
  const card = createCard({
    setInterval(callback, delay) {
      assert.equal(delay, 1000);
      tick = callback;
      return 42;
    },
    clearInterval(id) {
      assert.equal(id, 42);
      tick = undefined;
    },
  });
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([10, 20, 0, 10, 30]);
  states["switch.site"].attributes.session_ends_at = new Date(Date.now() + 60000).toISOString();
  await render(card, makeHass(states));
  card.connectedCallback();
  assert.equal(card.countdown.hidden, false);
  card.endsAt = Date.now() - 1000;
  tick();
  assert.equal(card.countdown.hidden, true);
  card.disconnectedCallback();
  assert.equal(tick, undefined);
});

test("missing polling sensors and translations leave an unavailable switch inert", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = siteStates("site", [1, 2, 3, 4, 5]);
  delete states["switch.site"].attributes.source;
  delete states["sensor.site_grid_w"];
  delete states["sensor.site_battery_charge_pct"];
  states["switch.site"].state = "unavailable";
  const hass = makeHass(states);
  card.hass = { ...hass, localize: () => undefined, connection: { connected: false } };
  assert.equal(card.button.title, "");
  assert.equal(card.button.textContent, "");
  await render(card, { ...hass, language: undefined });
  assert.equal(card.status.textContent, "Live Power unavailable");
  assert.deepEqual(displayedValues(card), ["1", "2", "—", "4", "—"]);
  assert.equal(card.routes.grid.hidden, true);
  assert.equal(card.button.disabled, true);
  await card.button.click();
  assert.equal(card.feedback.hidden, true);
});

test("late translation responses cannot overwrite a newer language or trigger another load", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([500, 500, 0, 0, 50]);
  for (const failed of [false, true]) {
    let finish;
    const stale = new Promise((resolve, reject) => { finish = failed ? reject : resolve; });
    card.hass = { ...makeHass(states), loadBackendTranslation: () => stale };
    const prior = card.translationRequest;
    await render(card, makeHass(states, { language: "de" }));
    const current = card.translationRequest;
    if (failed) {
      finish(new Error("Interrupted"));
      await assert.rejects(prior, /Interrupted/);
    } else {
      finish(String);
      await prior;
    }
    assert.equal(card.translationRequest, current);
    assert.equal(card.heading.textContent, "Enphase Live-Leistung");
  }
});

test("retries translations after the Home Assistant connection recovers", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const hass = makeHass(siteStates("site", [1, 2, 3, 4, 5]));
  const failed = new Error("Connection interrupted");

  card.hass = { ...hass, loadBackendTranslation: async () => { throw failed; } };
  await assert.rejects(card.translationRequest, failed);
  assert.equal(card.button.disabled, true);

  card.hass = { ...hass, connection: { connected: false } };
  assert.deepEqual(hass.requests, []);
  await render(card, { ...hass, connection: { connected: true } });
  assert.equal(card.button.disabled, false);
  assert.equal(card.button.textContent, "Start");
});

test("only renders complete frames as the source changes", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polled = siteStates("site", [1, 2, 3, 4, 5]);
  const live = siteStates("site", [10, 20, -30, -40, 50], "live_status", true);
  const sampled = siteStates("site", [100, 200, 300, 400, 60], "mqtt_sample");
  const hass = makeHass(polled, { language: "de" });
  await render(card, hass);
  assert.deepEqual(hass.requests, [["common", "enphase_ev"], ["entity", "enphase_ev"]]);
  assert.equal(card.heading.textContent, "Enphase Live-Leistung");
  assert.equal(card.status.textContent, "Regelmäßige Abfrage");
  assert.equal(
    card.readings.solar_w.querySelector(".label").textContent,
    catalogFor("de").entity.sensor.current_production_power.name,
  );
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);

  const wrongStamp = reading("site", "grid_w", -30, "live_status", "2026-12-04T00:00:01+00:00");
  card.hass = { ...hass, states: { ...live, [wrongStamp.entity_id]: wrongStamp } };
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
  assert.equal(card.card.dataset.source, "polling");
  card.hass = { ...hass, states: live };
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.readings.battery_charge_pct.querySelector("ha-icon").attributes.get("icon"), "mdi:battery-50");
  assert.equal(card.card.dataset.source, "live_status");
  assert.equal(card.status.textContent, "In Echtzeit");
  assert.equal(card.readings.grid_w.querySelector(".direction").textContent, "Speist ins Netz ein");
  assert.equal(card.readings.battery_w.querySelector(".direction").textContent, "Lädt");
  assert.match(card.sampleTime.textContent, /^Aktualisiert um /);

  card.hass = { ...hass, states: { ...sampled, "sensor.site_home_w": live["sensor.site_home_w"] } };
  assert.equal(card.card.dataset.source, "live_status");
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  card.hass = { ...hass, states: sampled };
  assert.equal(card.status.textContent, "MQTT-Messwerte");
  assert.deepEqual(displayedValues(card), ["100", "200", "300", "400", "60"]);

  card.hass = { ...hass, states: { ...polled, "sensor.site_home_w": sampled["sensor.site_home_w"] } };
  assert.equal(card.card.dataset.source, "mqtt_sample");
  card.hass = { ...hass, states: polled };
  assert.equal(card.card.dataset.source, "polling");
  assert.equal(card.footer.hidden, true);
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
});

test("direction changes keep both localized labels available for stable row sizing", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const hass = makeHass(siteStates("site", [10, 20, 0, 0, 50]), { language: "de" });
  await render(card, hass);
  const grid = card.readings.grid_w;
  const battery = card.readings.battery_w;
  assert.equal(grid.querySelector(".direction").textContent, "Inaktiv");
  assert.equal(grid.querySelector(".reserve-positive").textContent, "Bezieht Strom aus dem Netz");
  assert.equal(grid.querySelector(".reserve-negative").textContent, "Speist ins Netz ein");
  assert.equal(battery.querySelector(".reserve-positive").textContent, "Entlädt");
  assert.equal(battery.querySelector(".reserve-negative").textContent, "Lädt");
  card.hass = { ...hass, states: siteStates("site", [10, 20, 4, 6, 50]) };
  assert.equal(grid.querySelector(".direction").textContent, "Bezieht Strom aus dem Netz");
  assert.equal(battery.querySelector(".direction").textContent, "Entlädt");
  card.hass = hass;
  assert.equal(battery.querySelector(".direction").textContent, "Inaktiv");
});

test("late Grid Mode keeps its place without showing a value from another frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const live = siteStates("site", [10, 20, 0, -40, 50], "live_status", true);
  const grid = "sensor.site_grid_mode";
  live["switch.site"].attributes.context_entities = { grid_mode: grid };
  live[grid] = reading("site", "grid_mode", "on_grid", "live_status", stamp);
  const hass = makeHass(live);
  const gridLabels = catalogFor("en").entity.sensor.grid_mode.state;
  hass.formatEntityState = (state) => gridLabels[state.state] ?? state.state;
  await render(card, hass);
  const mode = card.mode.querySelector(".current");
  const icon = card.mode.querySelector("ha-icon").attributes;
  assert.equal(mode.textContent, "On Grid");
  assert.equal(icon.get("icon"), "mdi:check-circle-outline");

  // Dedicated relay readings have no shared frame timestamp.
  const relay = reading("site", "grid_mode", "off_grid", "polling");
  card.hass = { ...hass, states: { ...live, [grid]: relay } };
  assert.equal(mode.textContent, "Off Grid");
  assert.equal(icon.get("icon"), "mdi:transmission-tower-off");

  const next = "2026-12-04T00:00:05Z";
  const states = { ...live };
  for (const field of fields) {
    const id = `sensor.site_${field}`;
    states[id] = reading("site", field, live[id].state, "live_status", next);
  }
  card.hass = { ...hass, states };
  assert.equal(card.sampleTime.dateTime, next);
  assert.equal(card.mode.hidden, false);
  assert.equal(mode.textContent, "—");
  assert.equal(icon.get("icon"), "mdi:clock-outline");
  const updated = reading("site", "grid_mode", "off_grid", "live_status", next);
  card.hass = { ...hass, states: { ...states, [grid]: updated } };
  assert.equal(mode.textContent, "Off Grid");
  assert.equal(icon.get("icon"), "mdi:transmission-tower-off");
});

test("the charge icon only represents percentages in range", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  for (const [level, expected] of [
    [0, "battery-outline"], ["unknown", "battery-outline"], [100, "battery"],
    ["unavailable", "battery-outline"], [-1, "battery-outline"], [101, "battery-outline"],
    [10, "battery-10"], [54.5, "battery-50"], [99, "battery-90"],
  ]) {
    await render(card, makeHass(siteStates("site", [1, 2, 3, 4, level])));
    assert.equal(card.readings.battery_charge_pct.querySelector("ha-icon").attributes.get("icon"), "mdi:" + expected);
  }
});

test("charger power updates independently of the shared site frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const live = siteStates("site", [10, 20, -30, -40, 50], "live_status", true);
  const charger = "sensor.iq_ev_charger_power";
  const grid = "sensor.site_grid_mode";
  live["switch.site"].attributes.context_entities = { charger_power: [charger], grid_mode: grid };
  live[grid] = reading("site", "grid_mode", "On Grid", "live_status");
  const chargePower = (state, received) => ({
    entity_id: charger,
    state,
    attributes: {
      friendly_name: "IQ EV Charger Power",
      sampled_at_utc: received,
      unit_of_measurement: "W",
    },
  });
  const hass = makeHass({ ...live, [charger]: chargePower("7080.29", "2026-12-04T00:00:10Z") });
  await render(card, hass);
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.chargers.hidden, false);
  assert.equal(card.mode.querySelector(".current").textContent, "On Grid");
  const [chargerRow] = card.chargers.children;
  assert.equal(chargerRow.querySelector(".name").textContent, "IQ EV Charger Power");
  const power = chargerRow.querySelector(".power");
  assert.equal(power.querySelector(".value").textContent, "7.1");
  assert.equal(power.title, "7,080 W");

  const nextStamp = "2026-12-04T00:00:20Z";
  const mixed = {
    ...live,
    "sensor.site_solar_w": reading("site", "solar_w", 11, "live_status", nextStamp),
    [grid]: reading("site", "grid_mode", "Off Grid", "live_status", nextStamp),
  };
  card.hass = { ...hass, states: { ...mixed, [charger]: chargePower("7057.18", nextStamp) } };
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.sampleTime.dateTime, stamp);
  assert.equal(card.mode.querySelector(".current").textContent, "On Grid");
  assert.equal(power.title, "7,057 W");
  card.hass = { ...hass, states: { ...mixed, [charger]: chargePower("12.7", nextStamp) } };
  assert.equal(power.querySelector(".value").textContent, "13");
  assert.equal(power.title, "13 W");
  assert.equal(power.querySelector(".unit").textContent, " W");
  assert.ok(card.chargers.children[0] === chargerRow);
  card.hass = { ...hass, states: { ...mixed, [charger]: chargePower("unavailable", nextStamp) } };
  assert.equal(card.chargers.children.length, 0);
  assert.equal(card.mode.querySelector(".current").textContent, "On Grid");
});

test("changing the selected site clears the previous site's readings while awaiting a frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.first" });
  const first = siteStates("first", [10, 20, 30, 40, 50], "live_status", true);
  const second = siteStates("second", [11, 21, 31, 41, 51], "mqtt_sample");
  const hass = makeHass({ ...first, ...second, "sensor.second_solar_w": undefined });
  await render(card, hass);
  assert.deepEqual(displayedValues(card), ["10", "20", "30", "40", "50"]);
  assert.equal(card.readings.solar_w.title, "10");

  card.setConfig({ entity: "switch.second" });
  assert.deepEqual(displayedValues(card), ["—", "—", "—", "—", "—"]);
  assert.ok(Object.values(card.readings).every((reading) => reading.title === ""));
  assert.equal(card.readings.battery_charge_pct.querySelector("ha-icon").attributes.get("icon"), "mdi:battery-outline");
  assert.equal(card.routes.solar.hidden, true);
  assert.equal(card.status.textContent, "Connecting");
  assert.equal(card.footer.hidden, true);
  assert.equal(card.chargers.hidden, true);
  card.hass = { ...hass, states: { ...first, ...second } };
  assert.deepEqual(displayedValues(card), ["11", "21", "31", "41", "51"]);
});

test("Start and Stop target the selected switch and report localized service errors", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polled = siteStates("site", [1, 2, 3, 4, 5]);
  const live = siteStates("site", [1, 2, 3, 4, 5], "live_status", true);
  live["switch.site"].attributes.session_ends_at = new Date(Date.now() + 90_000).toISOString();
  const calls = [];
  let rejectService;
  const hass = makeHass(polled, {
    language: "es",
    callService(domain, action, data) {
      calls.push([domain, action, data.entity_id]);
      if (action === "turn_off") {
        return new Promise((_resolve, reject) => { rejectService = reject; });
      }
    },
  });
  await render(card, hass);
  assert.equal(card.button.textContent, "Iniciar");
  await card.button.click();
  assert.deepEqual(calls, [["switch", "turn_on", "switch.site"]]);
  card.hass = { ...hass, states: live };
  assert.equal(card.button.textContent, "Detener");
  assert.equal(card.button.attributes.get("aria-pressed"), "true");
  assert.equal(card.countdown.hidden, false);
  assert.match(card.countdown.querySelector("span").textContent, /^Quedan \d+:\d{2}$/);
  const stopping = card.button.click();
  assert.equal(card.button.disabled, true);
  rejectService(new Error("Offline"));
  await stopping;
  assert.deepEqual(calls.at(-1), ["switch", "turn_off", "switch.site"]);
  assert.equal(card.button.disabled, false);
  assert.equal(card.feedback.hidden, false);
  assert.equal(
    card.feedback.textContent,
    "Home Assistant no pudo cambiar la sesión de potencia en directo.",
  );
});

test("uses the localized switch name in the setup prompt and updates on a language change", async () => {
  const card = createCard();
  card.setConfig({});
  await render(card, makeHass({}, { language: "de" }));
  assert.equal(
    card.status.textContent,
    "Wähle in den Karteneinstellungen den Enphase-Schalter „Live-Leistung“.",
  );
  await render(card, makeHass({}, { language: "es" }));
  assert.equal(
    card.status.textContent,
    "Selecciona el interruptor «Potencia en directo» de Enphase en los ajustes de la tarjeta.",
  );
});

test("distinguishes an unavailable Live Power switch from an incorrect selection", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polling = siteStates("site", [1, 2, 3, 4, 5]);
  const hass = {
    ...makeHass({
      ...polling,
      "switch.site": {
        entity_id: "switch.site",
        state: "unavailable",
        attributes: { friendly_name: "Renamed by the user" },
      },
      "switch.storm_guard": {
        entity_id: "switch.storm_guard",
        state: "unavailable",
        attributes: { friendly_name: "Storm Guard" },
      },
    }, { language: "de" }),
    entities: {
      "switch.site": { platform: "enphase_ev", translation_key: "live_power" },
      "switch.storm_guard": { platform: "enphase_ev", translation_key: "storm_guard" },
    },
  };
  await render(card, hass);
  assert.equal(card.status.textContent, "Live-Leistung nicht verfügbar");
  assert.equal(card.flow.hidden, true);
  assert.equal(card.button.disabled, true);

  card.hass = { ...hass, states: polling };
  assert.equal(card.status.textContent, "Regelmäßige Abfrage");
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
  assert.equal(card.button.disabled, false);

  card.hass = hass;
  card.setConfig({ entity: "switch.storm_guard" });
  assert.match(card.status.textContent, /^Wähle in den Karteneinstellungen/);
  card.setConfig({ entity: "switch.missing" });
  assert.match(card.status.textContent, /^Wähle in den Karteneinstellungen/);
});

test("all locale catalogs mirror the card messages and preserve interpolation", () => {
  const english = catalogFor("en").common;
  const placeholders = (value) => value.match(/\{\w+\}/g) ?? [];
  for (const file of readdirSync(translationPath)) {
    const language = path.basename(file, ".json");
    const { common: localized, entity } = catalogFor(language);
    assert.ok(entity.sensor.system_profile_status.state_attributes.effective_profile.name.trim());
    for (const status of ["pending", "failed", "unconfirmed"]) {
      assert.ok(entity.select.system_profile.state_attributes.control_update_status.state[status].trim());
    }
    assert.deepEqual(Object.keys(localized), Object.keys(english), language);
    for (const [key, message] of Object.entries(english)) {
      assert.ok(localized[key].trim(), `${language}: ${key}`);
      assert.deepEqual(placeholders(localized[key]), placeholders(message), `${language}: ${key}`);
      if (!language.startsWith("en")) {
        assert.notEqual(localized[key], message, `${language}: ${key}`);
      }
    }
  }
});

test("each active source keeps its own route to the loads across live frames", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const cases = [
    [[4800, 4800, 0, 0], ["solar"], "home", "direct"],
    [[0, 3200, 1400, 1800], ["grid", "battery"], "home", "parallel"],
    [[2000, 5200, 1400, 1800], ["solar", "grid", "battery"], "home", "parallel"],
    [[1000, 0, 500, -1500], ["solar", "grid"], "battery", "parallel"],
    [[1000, 0, -1500, 500], ["solar", "battery"], "grid", "parallel"],
    [[5000, 3200, 0, -1800], ["solar"], "home battery", "direct"],
    [[4000, 3200, -800, 0], ["solar"], "home grid", "direct"],
    [[3600, 3200, 1400, -1800], ["solar", "grid"], "home battery", "parallel"],
    [[6200, 3200, -1200, -1800], ["solar"], "home grid battery", "direct"],
    [[0, 3200, 0, 3200], ["battery"], "home", "direct"],
    [[0, 3200, 3200, "unavailable"], ["grid"], "home", "direct"],
    [[800, 0, 0, 0], [], "", "idle"],
    [[0, 0, -900, 900], ["battery"], "grid", "direct"],
    [[500, 3800, -100, 3400], ["solar", "battery"], "home grid", "parallel"],
    [[2100, 2200, -1100, 1200], ["solar", "battery"], "home grid", "parallel"],
    [[0, 0, 2400, -2400], ["grid"], "battery", "direct"],
    [[0, 0, 0, 0], [], "", "idle"],
  ];
  for (const [values, sources, loads, mode] of cases) {
    const states = liveSiteWatts([...values, 76]);
    await render(card, makeHass(states));
    const active = Object.keys(card.routes).filter((key) => !card.routes[key].hidden);
    assert.deepEqual(active, sources);
    assert.equal(card.junction.dataset.loads, loads);
    assert.equal(card.junction.dataset.parallel, String(mode === "parallel"));
  }
});

test("small flows use whole watts without losing direction or sub-watt activity", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const live = liveSiteWatts([49.4, 50, -0.0126, 0.3, 76]);
  live["sensor.site_grid_w"].attributes.unit_of_measurement = "kW";
  await render(card, makeHass(live, { language: "de" }));
  assert.equal(card.readings.battery_w.title, "<1 W");
  assert.equal(card.readings.grid_w.title, "13 W");
  assert.deepEqual(displayedValues(card), ["49", "0,1", "13", "<1", "76"]);
  assert.equal(card.readings.grid_w.querySelector(".unit").textContent, " W");
  assert.equal(card.readings.home_w.querySelector(".unit").textContent, " kW");
  assert.equal(card.junction.dataset.loads, "home grid");
  assert.equal(card.routes.battery.hidden, false);
});

function deferredService() {
  let resolve, reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  const calls = [];
  return {
    calls, resolve, reject,
    callService(domain, service, data) {
      calls.push([domain, service, { ...data }]);
      return promise;
    },
  };
}

function profileFixture() {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([500, 3800, -100, 3400, 81]);
  states["switch.site"].attributes.context_entities = {
    system_profile_select: "select.renamed",
    system_profile: "sensor.confirmed",
  };
  states["sensor.confirmed"] = reading("site", "confirmed", "Savings", "polling");
  states["select.renamed"] = {
    entity_id: "select.renamed", state: "Savings",
    attributes: { options: ["Savings", "Self-Consumption"], control_update_status: "idle" },
  };
  const service = deferredService();
  return { card, states, service, hass: makeHass(states, service) };
}

test("profile selection follows site options and pending status across mixed meter frames", async () => {
  const { card, states, service, hass } = profileFixture();
  await render(card, hass);
  const select = card.profileSelect;
  const status = card.profile.querySelector(".request");
  const control = states["select.renamed"];
  assert.equal(select.hidden, false);
  assert.equal(select.value, "Savings");
  assert.deepEqual(select.children.map((item) => item.textContent), control.attributes.options);
  const first = select.children[0];
  await select.change();
  select.value = "invalid";
  await select.change();
  select.value = "Self-Consumption";
  const request = select.change();
  assert.equal(select.disabled, true);
  assert.equal(status.textContent, "Pending");
  assert.equal(card.profile.querySelector(".effective").textContent, "Effective Profile · Savings");
  await select.change();
  assert.deepEqual(service.calls, [["select", "select_option", {
    entity_id: "select.renamed", option: "Self-Consumption",
  }]]);
  states["sensor.site_home_w"].attributes.live_status_received_at_utc = "later";
  control.state = "Self-Consumption";
  control.attributes.control_update_status = "pending";
  card.hass = hass;
  service.resolve();
  await request;
  assert.equal(select.children[0], first);
  assert.equal(select.disabled, true);
  assert.equal(card.profile.querySelector(".value").textContent, "Self-Consumption");
  control.state = "Savings";
  control.attributes.control_update_status = "unconfirmed";
  card.hass = hass;
  assert.equal(status.textContent, "Unconfirmed");
  assert.equal(card.profile.querySelector(".effective").textContent, "");
  assert.equal(select.value, "Savings");
  assert.equal(select.disabled, false);
  control.attributes.control_update_status = "confirmed";
  card.hass = hass;
  assert.equal(status.textContent, "");
});

test("the profile menu also works with Live Power off and no profile sensor", async () => {
  const { card, states, hass } = profileFixture();
  states["switch.site"].state = "off";
  delete states["sensor.confirmed"];
  const control = states["select.renamed"];
  hass.callService = async (_domain, _service, data) => {
    control.state = data.option;
    control.attributes.control_update_status = "confirmed";
  };
  await render(card, hass);
  assert.equal(card.profileSelect.disabled, false);
  card.profileSelect.value = "Self-Consumption";
  await card.profileSelect.change();
  assert.equal(card.profile.querySelector(".value").textContent, "Self-Consumption");
  control.attributes.options = ["Self-Consumption", "Backup"];
  card.hass = hass;
  assert.equal(card.profileSelect.children[1].value, "Backup");
});

test("an available profile menu accepts a first selection when the current state is unknown", async () => {
  const { card, states, service, hass } = profileFixture();
  delete states["sensor.confirmed"];
  states["select.renamed"].state = "unknown";
  await render(card, hass);
  assert.equal(card.profile.hidden, false);
  assert.equal(card.profileSelect.disabled, false);
  assert.equal(card.profileSelect.value, "");
  assert.equal(card.profile.querySelector(".value").textContent, "—");
  card.profileSelect.value = "Savings";
  const request = card.profileSelect.change();
  assert.deepEqual(service.calls, [["select", "select_option", {
    entity_id: "select.renamed", option: "Savings",
  }]]);
  service.resolve();
  await request;
});

test("profile errors restore the current option and read-only sites keep their sensor", async () => {
  const { card, states, hass } = profileFixture();
  hass.callService = async () => { throw Error("Rejected"); };
  await render(card, hass);
  const select = card.profileSelect;
  select.value = "Self-Consumption";
  await select.change();
  assert.equal(card.profile.querySelector(".request").textContent, "Failed");
  assert.equal(select.value, "Savings");
  assert.equal(select.disabled, false);
  card.hass = { ...hass, connection: { connected: false } };
  assert.equal(select.disabled, true);
  states["select.renamed"].state = "unavailable";
  card.hass = hass;
  assert.equal(select.hidden, true);
  assert.equal(card.profile.querySelector(".value").textContent, "Savings");
  assert.equal(card.profile.querySelector(".request").textContent, "");
});

test("a rejected profile selection keeps another client's pending change locked", async () => {
  const { card, states, service, hass } = profileFixture();
  await render(card, hass);
  card.profileSelect.value = "Self-Consumption";
  const request = card.profileSelect.change();
  const control = states["select.renamed"];
  states["select.renamed"] = {
    ...control, attributes: { ...control.attributes, control_update_status: "pending" },
  };
  card.hass = hass;
  service.reject(Error("Already pending"));
  await request;
  assert.equal(card.profileSelect.disabled, true);
  assert.equal(card.profile.querySelector(".request").textContent, "Pending");
  assert.equal(card.profileSelect.value, "Savings");
  states["select.renamed"] = control;
  card.hass = hass;
  assert.equal(card.profileSelect.disabled, false);
  assert.equal(card.profile.querySelector(".request").textContent, "");
});

test("late profile errors cannot affect a newly selected site", async () => {
  const { card, states, service, hass } = profileFixture();
  Object.assign(states, siteStates("other", [1, 2, 3, 4, 5]));
  await render(card, hass);
  card.profileSelect.value = "Self-Consumption";
  const request = card.profileSelect.change();
  card.setConfig({ entity: "switch.other" });
  service.reject(Error("Rejected"));
  await request;
  assert.equal(card.profile.hidden, true);
  assert.equal(card.failedProfileState, undefined);
});

test("localized power magnitudes, profile and PowerMatch follow the displayed frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const live = liveSiteWatts([4800, 3190, -1.6, -10, 76]);
  live["sensor.site_grid_w"].attributes.unit_of_measurement = "kW";
  live["sensor.site_battery_charge_pct"].attributes.power_match = {
    enabled: true, active_microinverters: 1, total_microinverters: 12,
  };
  live["switch.site"].attributes.context_entities = { system_profile: "sensor.site_profile" };
  live["sensor.site_profile"] = reading("site", "profile", "AI Optimization", "polling");
  await render(card, makeHass(live, { language: "de" }));
  assert.deepEqual(displayedValues(card), ["4,8", "3,2", "1,6", "10", "76"]);
  assert.equal(card.readings.solar_w.querySelector(".unit").textContent, " kW");
  assert.equal(card.readings.battery_w.querySelector(".unit").textContent, " W");
  assert.equal(card.profile.querySelector(".value").textContent, "AI Optimization");
  assert.equal(card.powerMatchRow.querySelector(".setting strong").textContent, "Aktiviert");
  assert.equal(card.powerMatchRow.querySelector(".counts strong").textContent, "1 von 12 aktiv");
  const missing = siteStates("site", [4000, 4000, 0, 0, 75], "live_status", true);
  card.hass = makeHass(missing, { language: "de" });
  assert.equal(card.powerMatchRow.hidden, false);
  assert.equal(card.powerMatchRow.querySelector(".setting strong").textContent, "—");
  assert.equal(card.powerMatchRow.querySelector(".counts strong").textContent, "—");
  live["sensor.site_battery_charge_pct"].attributes.power_match.enabled = false;
  card.hass = makeHass(live, { language: "de" });
  assert.equal(card.powerMatchRow.querySelector(".setting strong").textContent, "Deaktiviert");
  assert.equal(card.powerMatchRow.querySelector(".counts strong").textContent, "1 von 12 aktiv");
  card.hass = makeHass(siteStates("site", [10, 20, 10, 0, 75]), { language: "de" });
  assert.equal(card.profile.hidden, true);
  assert.equal(card.powerMatchRow.hidden, true);
});

test("charger rows pair power and plug by device even when sensors are missing", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = siteStates("site", [1, 2, 3, 4, 5]);
  states["switch.site"].attributes.context_entities = {
    charger_plugs: ["plugA", "plugB"], charger_power: ["powerB"],
  };
  states.plugA = { state: "off", attributes: {} };
  states.plugB = { state: "on", attributes: {} };
  states.powerB = { state: "0", attributes: { unit_of_measurement: "W", actual_charging: false } };
  const hass = {
    ...makeHass(states),
    entities: { plugA: { device_id: "a" }, plugB: { device_id: "b" }, powerB: { device_id: "b" } },
    devices: { a: { name: "First" }, b: { name_by_user: "Driveway" } },
  };
  await render(card, hass);
  const [first, second] = card.chargers.children;
  assert.equal(first.querySelector(".power").hidden, true);
  assert.equal(first.querySelector(".connection").querySelector(".plug").textContent, "off");
  assert.equal(second.querySelector(".name").textContent, "Driveway");
  const connection = second.querySelector(".connection");
  assert.equal(connection.querySelector(".plug").textContent, "on");
  assert.equal(connection.dataset.idle, "true");
  assert.match(connection.querySelector(".idle").textContent, /Not charging/);
  assert.equal(second.querySelector(".power").querySelector(".value").textContent, "0.0");
  for (const actual_charging of [true, null, undefined]) {
    const powerB = { state: "0", attributes: { unit_of_measurement: "W", actual_charging } };
    card.hass = { ...hass, states: { ...states, powerB } };
    assert.equal(connection.dataset.idle, "false");
  }
  card.hass = { ...hass, states: { ...states, powerB: { ...states.powerB, state: "7000" } } };
  assert.equal(connection.dataset.idle, "false");
  assert.equal(connection.querySelector(".plug").textContent, "on");
  card.hass = { ...hass, states: { ...states, powerB: undefined } };
  assert.equal(second.querySelector(".power").hidden, true);
  assert.equal(connection.querySelector(".plug").textContent, "on");
  assert.equal(connection.querySelector(".idle").textContent, "");
});

test("unnamed chargers without registry entries keep independent localized labels", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 1000, 1000, 0, 70]);
  states["switch.site"].attributes.context_entities = {
    charger_plugs: ["plug"], charger_power: ["power"],
  };
  states.plug = { state: "on", attributes: {} };
  states.power = { state: "300", attributes: { unit_of_measurement: "W" } };
  await render(card, makeHass(states, { language: "de" }));
  const labels = catalogFor("de").entity;
  const [plug, power] = card.chargers.children;
  assert.equal(plug.querySelector(".name").textContent, labels.binary_sensor.plugged_in.name);
  assert.equal(power.querySelector(".name").textContent, labels.sensor.power.name);
});

test("battery-free sites synchronize only the advertised channels", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = siteStates("site", [900, 500, -400], "mqtt_sample");
  const entities = states["switch.site"].attributes.power_entities;
  delete entities.battery_w;
  delete entities.battery_charge_pct;
  delete states["sensor.site_battery_w"];
  delete states["sensor.site_battery_charge_pct"];
  const hass = makeHass(states);
  await render(card, hass);
  assert.equal(card.summary.hidden, true);
  assert.equal(card.readings.battery_w.hidden, true);
  assert.equal(card.routes.battery.hidden, true);
  assert.equal(card.junction.dataset.loads, "home grid");
  assert.equal(card.card.dataset.source, "mqtt_sample");
  assert.deepEqual(displayedValues(card).slice(0, 3), ["900", "500", "-400"]);

  states["sensor.site_solar_w"] = reading("site", "solar_w", 800, "mqtt_sample", "2026-12-04T00:01:00Z");
  card.hass = hass;
  assert.equal(displayedValues(card)[0], "900");
  delete entities.home_w;
  delete entities.grid_w;
  card.hass = hass;
  assert.equal(displayedValues(card)[0], "800");
  assert.equal(card.readings.home_w.hidden, true);
  assert.equal(card.readings.grid_w.hidden, true);
  assert.equal(card.routes.solar.hidden, true);
  card.hass = makeHass(liveSiteWatts([900, 500, -300, -100, 45]));
  assert.equal(card.summary.hidden, false);
  assert.equal(card.readings.battery_w.hidden, false);
  assert.equal(card.readings.home_w.hidden, false);
});

test("standalone EVSE renders live grid without a solar sensor", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 0, 379, 0, 0]);
  states["switch.site"].attributes.power_entities = { grid_w: "sensor.site_grid_w" };
  const hass = makeHass(states);
  await render(card, hass);
  assert.equal(card.card.dataset.source, "live_status");
  assert.equal(card.readings.solar_w.hidden, true);
  assert.equal(card.readings.home_w.hidden, true);
  assert.equal(card.readings.battery_w.hidden, true);
  assert.equal(card.readings.grid_w.hidden, false);
  assert.equal(card.readings.grid_w.title, "379 W");
  assert.equal(card.sampleTime.dateTime, stamp);
});

test("standalone phase views preserve signed readings, zeros and missing values", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 0, 379, 0, 0]);
  const control = states["switch.site"];
  control.attributes.power_entities = { grid_w: "sensor.site_grid_w" };
  control.attributes.data_source = "standalone_evse";
  control.attributes.context_entities = { charger_power: ["sensor.charger"] };
  const grid = states["sensor.site_grid_w"];
  grid.attributes.phase_measurements = {
    l1: { grid_w: -120, charger_w: 0, voltage_v: 230.5, current_a: 0 },
    l2: { grid_w: 0, charger_w: 1234, voltage_v: null },
    l3: { grid_w: 499, charger_w: 0, current_a: "0" },
  };
  states["sensor.charger"] = {
    entity_id: "sensor.charger",
    state: "1234",
    attributes: { unit_of_measurement: "W", source: "live_status", sampled_at_utc: stamp },
  };
  const hass = makeHass(states);
  await render(card, hass);
  const cell = (field, phase) => card.phasePanel
    .querySelector(`[data-field="${field}"]`).querySelector(`[data-phase="${phase}"]`);
  assert.equal(card.phasePanel.hidden, false);
  assert.equal(card.phaseSelect.value, "agg");
  assert.equal(card.evseReading.hidden, false);
  assert.equal(card.readings.grid_w.title, "379 W");
  assert.equal(card.readings.grid_w.querySelector(".value").textContent, "379");
  assert.equal(card.readings.grid_w.querySelector(".unit").textContent, " W");
  assert.equal(card.evseReading.title, "1,234 W");
  assert.equal(cell("grid_w", "l1").textContent, "-120 W");
  assert.equal(cell("current_a", "l1").textContent, "0 A");
  assert.equal(cell("voltage_v", "l2").textContent, "—");
  assert.equal(cell("current_a", "l3").textContent, "—");

  card.phaseSelect.value = "l1";
  card.phaseSelect.change();
  assert.equal(card.readings.grid_w.title, "-120 W");
  assert.equal(card.readings.grid_w.querySelector(".direction").textContent,
    catalogFor("en").common.live_power_card_exporting);
  assert.equal(card.evseReading.title, "0 W");
  assert.equal(card.evseReading.querySelector(".value").textContent, "0");
  assert.equal(card.evseReading.querySelector(".unit").textContent, " W");
  assert.equal(cell("grid_w", "l2").hidden, true);

  card.phaseSelect.value = "l2";
  card.phaseSelect.change();
  assert.equal(card.readings.grid_w.title, "0 W");
  assert.equal(card.evseReading.title, "1,234 W");

  states["sensor.charger"].attributes.sampled_at_utc = "old";
  card.phaseSelect.value = "agg";
  card.phaseSelect.change();
  assert.equal(card.evseReading.querySelector(".value").textContent, "—");

  card.hass = { ...hass, connection: { connected: false } };
  assert.equal(card.phasePanel.hidden, true);
  assert.equal(card.readings.grid_w.querySelector(".value").textContent, "—");
  assert.equal(card.footer.hidden, true);

  grid.attributes.phase_measurements = { l1: { grid_w: 0 } };
  card.hass = hass;
  assert.equal(card.phaseSelect.querySelector('[value="l2"]').disabled, true);
  card.phaseSelect.value = "l2";
  card.phaseSelect.change();
  assert.equal(card.phaseSelect.value, "agg");
  control.attributes.source = "polling";
  control.state = "off";
  card.hass = hass;
  assert.equal(card.phasePanel.hidden, true);
  assert.equal(card.readings.grid_w.querySelector(".value").textContent, "—");

  control.attributes.data_source = "gateway";
  control.attributes.source = "live_status";
  control.state = "on";
  card.hass = hass;
  assert.equal(card.phasePanel.hidden, true);
  assert.equal(card.evseReading.hidden, true);
});

test("standalone power magnitudes switch units at one kilowatt in every phase", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 0, 315.6, 0, 0]);
  const control = states["switch.site"];
  control.attributes.power_entities = { grid_w: "sensor.site_grid_w" };
  control.attributes.data_source = "standalone_evse";
  control.attributes.context_entities = { charger_power: ["sensor.charger"] };
  const grid = states["sensor.site_grid_w"];
  const charger = states["sensor.charger"] = {
    entity_id: "sensor.charger", state: "0",
    attributes: { unit_of_measurement: "W", source: "live_status", sampled_at_utc: stamp },
  };
  grid.attributes.phase_measurements = {
    l1: { grid_w: 192, charger_w: 0.3 },
    l2: { grid_w: 51.1, charger_w: 999 },
    l3: { grid_w: -38.4, charger_w: 1000 },
  };
  const hass = makeHass(states, { language: "de" });
  await render(card, hass);
  const display = (node) => [node.querySelector(".value").textContent, node.querySelector(".unit").textContent];
  for (const [phase, expectedGrid, expectedCharger] of [
    ["agg", ["316", " W"], ["0", " W"]],
    ["l1", ["192", " W"], ["<1", " W"]],
    ["l2", ["51", " W"], ["999", " W"]],
    ["l3", ["38", " W"], ["1,0", " kW"]],
  ]) {
    card.phaseSelect.value = phase;
    card.phaseSelect.change();
    assert.deepEqual(display(card.readings.grid_w), expectedGrid, phase);
    assert.deepEqual(display(card.evseReading), expectedCharger, phase);
  }
  assert.equal(card.readings.grid_w.title, "-38 W");
  assert.equal(card.readings.grid_w.querySelector(".direction").textContent,
    catalogFor("de").common.live_power_card_exporting);

  card.phaseSelect.value = "agg";
  card.phaseSelect.change();
  for (const [state, unit, expected] of [
    ["0", "W", ["0", " W"]],
    ["-0.2", "W", ["<1", " W"]],
    ["49.4", "W", ["49", " W"]],
    ["50", "W", ["50", " W"]],
    ["999", "W", ["999", " W"]],
    ["1000", "W", ["1,0", " kW"]],
    ["4250", "W", ["4,3", " kW"]],
    ["-0.192", "kW", ["192", " W"]],
    ["1", "kW", ["1,0", " kW"]],
  ]) {
    grid.state = state;
    grid.attributes.unit_of_measurement = unit;
    card.hass = hass;
    assert.deepEqual(display(card.readings.grid_w), expected, state);
  }
  charger.state = "unavailable";
  card.hass = hass;
  assert.deepEqual(display(card.evseReading), ["—", ""]);

  // The gateway route retains its original formatting.
  control.attributes.data_source = "gateway";
  grid.state = "51.1";
  grid.attributes.unit_of_measurement = "W";
  card.hass = hass;
  assert.deepEqual(display(card.readings.grid_w), ["0,1", " kW"]);
  assert.equal(card.phasePanel.hidden, true);
});

test("standalone phase telemetry survives missing aggregate values", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 0, 290, 0, 0]);
  const control = states["switch.site"];
  control.attributes.power_entities = { grid_w: "sensor.site_grid_w" };
  control.attributes.data_source = "standalone_evse";
  control.attributes.context_entities = { charger_power: ["sensor.charger"] };
  const grid = states["sensor.site_grid_w"];
  const charger = states["sensor.charger"] = {
    entity_id: "sensor.charger", state: "700",
    attributes: { unit_of_measurement: "W", source: "live_status", sampled_at_utc: stamp },
  };
  grid.attributes.phase_measurements = {
    l1: { grid_w: -200, charger_w: 700, voltage_v: 236.5, current_a: 3 },
    l2: { grid_w: 0, charger_w: 0, voltage_v: 235, current_a: 0 },
    l3: { voltage_v: 237 },
  };
  const hass = makeHass(states);
  await render(card, hass);
  const cell = (field, phase) => card.phasePanel
    .querySelector(`[data-field="${field}"]`).querySelector(`[data-phase="${phase}"]`);
  const select = (phase) => {
    card.phaseSelect.value = phase;
    card.phaseSelect.change();
  };
  const display = (node) => [node.querySelector(".value").textContent, node.querySelector(".unit").textContent];

  select("l1");
  grid.state = "unknown";
  card.hass = hass;
  assert.equal(card.phasePanel.hidden, false);
  assert.equal(card.phaseSelect.value, "l1");
  assert.equal(card.footer.hidden, false);
  assert.equal(card.sampleTime.dateTime, stamp);
  assert.deepEqual(display(card.readings.grid_w), ["200", " W"]);
  assert.equal(card.readings.grid_w.title, "-200 W");
  assert.deepEqual(display(card.evseReading), ["700", " W"]);
  assert.equal(cell("voltage_v", "l1").textContent, "236.5 V");
  assert.equal(cell("current_a", "l1").textContent, "3 A");

  select("agg");
  assert.deepEqual(display(card.readings.grid_w), ["—", ""]);
  assert.equal(card.readings.grid_w.querySelector(".direction").textContent, "—");
  assert.deepEqual(display(card.evseReading), ["700", " W"]);
  assert.equal(cell("grid_w", "l2").textContent, "0 W");
  assert.equal(cell("grid_w", "l3").textContent, "—");

  select("l2");
  assert.deepEqual(display(card.readings.grid_w), ["0", " W"]);
  assert.deepEqual(display(card.evseReading), ["0", " W"]);
  select("l3");
  assert.deepEqual(display(card.readings.grid_w), ["—", ""]);
  assert.deepEqual(display(card.evseReading), ["—", ""]);
  assert.equal(cell("voltage_v", "l3").textContent, "237 V");

  // A later charger aggregate must not replace the coherent phase snapshot.
  charger.attributes.sampled_at_utc = "2026-12-04T00:00:05+00:00";
  select("agg");
  assert.deepEqual(display(card.evseReading), ["—", ""]);
  select("l1");
  assert.deepEqual(display(card.evseReading), ["700", " W"]);

  // The other aggregate can also be absent without hiding its valid phases.
  grid.state = "290";
  charger.state = "unknown";
  charger.attributes.sampled_at_utc = stamp;
  select("agg");
  assert.deepEqual(display(card.readings.grid_w), ["290", " W"]);
  assert.deepEqual(display(card.evseReading), ["—", ""]);
  select("l1");
  assert.deepEqual(display(card.evseReading), ["700", " W"]);
  assert.equal(card.footer.hidden, false);
});

test("standalone partial frames require a live source and valid timestamp", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const states = liveSiteWatts([0, 0, "unknown", 0, 0]);
  const control = states["switch.site"];
  control.attributes.power_entities = { grid_w: "sensor.site_grid_w" };
  control.attributes.data_source = "standalone_evse";
  control.attributes.context_entities = { charger_power: ["sensor.charger"] };
  const grid = states["sensor.site_grid_w"];
  const phases = { l1: { grid_w: 0, charger_w: 700, voltage_v: 236, current_a: 3 } };
  grid.attributes.phase_measurements = phases;
  const charger = states["sensor.charger"] = {
    entity_id: "sensor.charger", state: "700",
    attributes: { unit_of_measurement: "W", source: "live_status", sampled_at_utc: stamp },
  };
  const hass = makeHass(states);
  await render(card, hass);
  const assertCurrent = () => {
    card.hass = hass;
    assert.equal(card.phasePanel.hidden, false);
    assert.equal(card.footer.hidden, false);
    assert.equal(card.evseReading.querySelector(".value").textContent, "700");
    card.phaseSelect.value = "l1";
    card.phaseSelect.change();
  };
  const assertCleared = () => {
    assert.equal(card.phasePanel.hidden, true);
    assert.equal(card.phaseSelect.value, "agg");
    assert.equal(card.footer.hidden, true);
    assert.equal(card.readings.grid_w.querySelector(".value").textContent, "—");
    assert.equal(card.evseReading.querySelector(".value").textContent, "—");
  };
  assertCurrent();

  for (const invalidStamp of [undefined, "", "invalid"]) {
    grid.attributes.live_status_received_at_utc = invalidStamp;
    charger.attributes.sampled_at_utc = invalidStamp;
    card.hass = hass;
    assertCleared();
    grid.attributes.live_status_received_at_utc = stamp;
    charger.attributes.sampled_at_utc = stamp;
    assertCurrent();
  }
  for (const source of ["polling", "mqtt_sample"]) {
    grid.attributes.source = source;
    card.hass = hass;
    assertCleared();
    grid.attributes.source = "live_status";
    assertCurrent();
  }

  grid.state = "unavailable";
  card.hass = hass;
  assertCleared();
  grid.state = "unknown";
  assertCurrent();

  // An expired backend frame removes its live metadata and phase attributes.
  grid.attributes = { unit_of_measurement: "W" };
  card.hass = hass;
  assertCleared();
  grid.attributes = {
    unit_of_measurement: "W", source: "live_status",
    live_status_received_at_utc: stamp, phase_measurements: phases,
  };
  assertCurrent();

  card.hass = { ...hass, connection: { connected: false } };
  assertCleared();
  assertCurrent();

  control.state = "off";
  control.attributes.source = "polling";
  card.hass = hass;
  assertCleared();
  control.state = "on";
  control.attributes.source = "live_status";
  assertCurrent();

  delete grid.attributes.phase_measurements;
  card.hass = hass;
  assert.equal(card.phasePanel.hidden, true);
  assert.equal(card.footer.hidden, false);
  assert.equal(card.evseReading.querySelector(".value").textContent, "700");
});

test("local gateway frames remain synchronized during fallback", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const local = siteStates("site", [900, 850, -100, 50, 90], "local_gateway", true);
  const grid = "sensor.site_grid_mode";
  local["switch.site"].attributes.context_entities = { grid_mode: grid };
  local[grid] = reading("site", "grid_mode", "on_grid", "mqtt_sample", "2026-12-04T00:00:05Z");
  const hass = makeHass(local);
  await render(card, hass);
  assert.equal(card.mode.dataset.grid, "on_grid");
  assert.equal(card.status.textContent, "Local gateway");
  assert.equal(card.card.dataset.source, "local_gateway");
  const polled = siteStates("site", [1, 2, 3, 4, 5]);
  card.hass = { ...hass, states: { ...polled, "sensor.site_grid_w": local["sensor.site_grid_w"] } };
  assert.equal(card.card.dataset.source, "local_gateway");
  card.hass = { ...hass, states: polled };
  assert.equal(card.card.dataset.source, "polling");
});
