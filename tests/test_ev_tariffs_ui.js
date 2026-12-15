const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const app = fs.readFileSync(path.join(__dirname, "../app.js"), "utf8");
const i18n = JSON.parse(fs.readFileSync(path.join(__dirname, "../i18n_source.json"), "utf8"));
const names = ["getChargers", "evConnectorRows", "evConnectorPrice", "evComparablePrice",
    "evTariffs", "evInfo", "renderListEv", "renderMapEv", "renderSummaryEv"];
const fns = names.map(name => {
    const m = app.match(new RegExp("^function " + name + "\\([^]*?^}", "m"));
    assert.ok(m, name); return m[0];
}).join("\n");
const list = {}, summary = {style: {}}, popups = [];
const context = vm.createContext({
    userPos: null, radiusKm: 0, sortDir: "asc", showFavsOnly: false, EV: {}, ELEC: null,
    REPORT_API: null, t: (key, vars = {}) => (i18n[key]?.lt || key).replace("{n}", vars.n),
    esc: s => String(s).replaceAll("<", "&lt;"), evUserNote: () => "", evStatusBadge: () => "",
    evStatus: () => null, isFav: () => false, favKey: () => "k", evNav: () => "", evReportRow: () => "",
    document: {getElementById: id => id === "stations-list" ? list : id === "summary" ? summary : {value: ""}},
    ensureMap: () => {}, setTimeout: () => {}, addUserMarker: () => {},
    map: {fitBounds() {}}, markersLayer: {clearLayers() { popups.length = 0; }},
    L: {divIcon: () => "", marker: () => ({bindPopup(html) { popups.push(html); return this; }, addTo() {}})},
});
vm.runInContext(fns, context);
const mk = (name, connectors, price = .05) => ({name, lat: 54.7, lon: 25.2, power_kw: 200, sockets: 4, connectors, price});
const ac = {standard: "Type 2", power_kw: 22, price_kwh: .29, count: 2};
const dc = {standard: "CCS", power_kw: 200, price_kwh: .37, count: 2};
const mixed = mk("Mixed", [ac, dc]);
const legacy = mk("Legacy", undefined);
const partial = mk("Partial", [{...ac, price_kwh: .20}, {...dc, price_kwh: null}]);
const expired = mk("Expired", [{...dc, price_kwh: .03, valid_until: "2001-01-01T00:00:00Z"}]);
const other = mk("Other", [{...dc, price_kwh: .32}]);
context.EV.chargers = [legacy, partial, other, mixed, expired];
assert.deepEqual(Array.from(context.getChargers().slice(0, 2), x => x.name), ["Mixed", "Other"]);
context.sortDir = "desc";
assert.deepEqual(Array.from(context.getChargers().slice(0, 2), x => x.name), ["Other", "Mixed"]);
assert.equal(context.evComparablePrice(partial, Date.now()), null);
assert.equal(context.evComparablePrice(expired, Date.now()), null);
assert.equal(context.evComparablePrice(mk("Reverse", [dc, ac]), Date.now()), .29);
context.renderListEv();
context.renderMapEv();
context.renderSummaryEv();
for (const html of [list.innerHTML, popups.join("")]) {
    assert.match(html, /Type 2 · 22 kW · ×2<\/span> <b>€0\.29\/kWh/);
    assert.match(html, /CCS · 200 kW · ×2<\/span> <b>€0\.37\/kWh/);
    assert.match(html, /Kaina nepatvirtinta/);
    assert.doesNotMatch(html, /€0\.05|€0\.03/);
}
assert.match(summary.innerHTML, /Stotelės su palyginamomis jungčių kainomis: 2/);
for (const key of ["ev_tariff_unknown", "ev_connector_unknown", "ev_comparable_count"]) {
    assert.equal(Object.keys(i18n[key]).length, 11);
}
