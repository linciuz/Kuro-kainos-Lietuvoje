const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const app = fs.readFileSync(path.join(__dirname, "../app.js"), "utf8");
const i18n = JSON.parse(fs.readFileSync(path.join(__dirname, "../i18n_source.json"), "utf8"));
const names = ["getChargers", "chargerKey", "evConnectorRows", "evConnectorPrice", "evComparablePrice",
    "evTariffs", "evInfo", "evAddress", "evNav", "evPopup", "evSharedPopup", "evStatusLabel", "evStatusBadge",
    "renderListEv", "renderMapEv", "renderSummaryEv"];
const fns = names.map(name => {
    const m = app.match(new RegExp("^function " + name + "\\((?:.*}$|[^]*?^})", "m"));
    assert.ok(m, name); return m[0];
}).join("\n");
const list = {}, summary = {style: {}}, search = {value: ""}, popups = [], icons = [], layers = [];
function element() {
    return {children: [], append(...nodes) { this.children.push(...nodes); }, setAttribute() {}};
}
const context = vm.createContext({
    userPos: null, radiusKm: 0, sortDir: "asc", showFavsOnly: false, EV: {}, ELEC: null,
    REPORT_API: null, t: (key, vars = {}) => (i18n[key]?.lt || key).replace(/\{(\w+)\}/g, (_, k) => vars[k]),
    esc: s => String(s).replaceAll("<", "&lt;"), evUserNote: () => "",
    evStatus: c => c.status, isFav: () => false, favKey: () => "k", evReportRow: () => "",
    document: {createElement: element,
        getElementById: id => id === "stations-list" ? list : id === "summary" ? summary : id === "search" ? search : {value: ""}},
    ensureMap: () => {}, setTimeout: () => {}, addUserMarker: () => {},
    map: {fitBounds() {}}, markersLayer: {getLayers: () => layers,
        clearLayers() { popups.length = icons.length = layers.length = 0; }},
    L: {divIcon: opts => icons.push(opts.html), marker: () => ({bindPopup(html) { popups.push(html); return this; },
        getPopup: () => ({update() {}}), addTo() { layers.push(this); },
        isPopupOpen() { return !!this.open; }, openPopup() { this.open = true; }})},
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
const [choices, rendered] = popups[0].children;
const popupRows = choices.children.map((_, i) => {
    choices.selectedIndex = i;
    choices.onchange();
    return rendered.innerHTML;
});
assert.equal(popupRows.length, context.EV.chargers.length);
for (const html of [list.innerHTML, popupRows.join("")]) {
    assert.match(html, /Type 2 · 22 kW · ×2<\/span> <b>€0\.29\/kWh/);
    assert.match(html, /CCS · 200 kW · ×2<\/span> <b>€0\.37\/kWh/);
    assert.match(html, /Kaina nepatvirtinta/);
    assert.doesNotMatch(html, /€0\.05|€0\.03/);
}
assert.match(summary.innerHTML, /Stotelės su palyginamomis jungčių kainomis: 2/);
for (const key of ["ev_tariff_unknown", "ev_connector_unknown", "ev_comparable_count", "ev_points"]) {
    assert.equal(Object.keys(i18n[key]).length, 11);
}

// Two distinct OCPI sites at one coordinate in Vilnius, 2026-12-17.
const yellowstone = {lat: 54.687644, lon: 25.262723, address: "Jasinskio 14B"};
const free = {...yellowstone, ocpi_id: "3305", sockets: 8, status: {s: "available", a: 4, t: 8},
    connectors: [{standard: "Type 2", power_kw: 22, price_kwh: null, count: 8}]};
const busy = {...yellowstone, ocpi_id: "3306", sockets: 2, status: {s: "busy", a: 0, t: 2},
    connectors: [{standard: "Type 2", power_kw: 22, price_kwh: null, count: 2}]};
context.EV.chargers = [busy, free];
context.renderMapEv();
assert.equal(popups.length, 1);
assert.match(icons[0], /ev-available.*ev-pin-count">2/);
const [picker, details] = popups[0].children;
assert.equal(picker.children.length, 2);
assert.match(picker.children[0].textContent, /4\/8.*#3305/);
assert.match(details.innerHTML, /Laisva 4\/8/);
picker.selectedIndex = 1;
picker.onchange();
assert.match(details.innerHTML, /Užimta \(0\/2\)/);
assert.doesNotMatch(details.innerHTML, /4\/8|×8/);
// A late report refresh must keep the selection, including across a new
// availability ordering. Closing the popup or filtering it out must stick.
layers[0].openPopup();
context.renderMapEv();
assert.ok(layers[0].isPopupOpen());
assert.equal(popups[0].children[0].selectedIndex, 1);
assert.match(popups[0].children[1].innerHTML, /Užimta \(0\/2\)/);
context.EV.chargers = [busy, {...free, status: null}];
context.renderMapEv();
assert.ok(layers[0].isPopupOpen());
assert.equal(popups[0].children[0].selectedIndex, 0);
assert.match(popups[0].children[1].innerHTML, /Užimta \(0\/2\)/);
context.EV.chargers = [free];
context.renderMapEv();
assert.ok(!layers[0].isPopupOpen());
context.EV.chargers = [busy];
context.renderMapEv();
assert.ok(!layers[0].isPopupOpen());
layers[0].openPopup();
context.renderMapEv();
assert.ok(layers[0].isPopupOpen());
layers[0].open = false;
context.renderMapEv();
assert.ok(!layers[0].isPopupOpen());
assert.match(icons[0], /ev-busy/);
assert.doesNotMatch(icons[0], /ev-pin-count/);
assert.match(popups[0], /Užimta \(0\/2\)/);

// The live record at Vaitkaus g. 13 has already dropped a retired point.
const vaitkaus = {ocpi_id: "4179", sockets: 2, status: {s: "down", a: 0, t: 1},
    connectors: [{standard: "Type 2", power_kw: 4, price_kwh: null, count: 2}]};
assert.match(context.evInfo(vaitkaus), /prieigų skaičius – 1$/);
assert.doesNotMatch(context.evTariffs(vaitkaus, Date.now()), /×2/);
assert.match(context.evTariffs({...vaitkaus, status: null}, Date.now()), /×2/);

// The hours notice is independent of the reported state and the tariff.
const lamp = {ocpi_id: "3682", operator: "In Balance grid, UAB", sockets: 1, streetlight_only: true,
    status: {s: "down", a: 0, t: 1}, address: "Kintų g. 13", city: "Vilnius"};
assert.match(context.evPopup(lamp), /Neprieinama[\s\S]*🌙 .*gatvių apšvietimą/);
assert.match(context.evPopup({...lamp, status: {s: "available", a: 1, t: 1}}), /Laisva 1\/1[\s\S]*🌙/);
assert.match(context.evInfo({...lamp, status: null}), /🌙/);
assert.doesNotMatch(context.evInfo({...lamp, status: {s: "down", t: 2}}), /🌙/);
assert.doesNotMatch(context.evInfo({...lamp, streetlight_only: false}), /🌙/);
assert.match(context.evStatusBadge({...lamp, streetlight_only: false}), /Neveikia/);
for (const lang of Object.keys(i18n.ev_status_free)) {
    assert.ok(i18n.ev_streetlights[lang] && i18n.ev_unavailable[lang]);
    assert.match(i18n.ev_stale_hint[lang], /Via Lietuv/);
    assert.match(i18n.ev_updated_ago[lang], /\{ago\}/);
    assert.match(i18n.ev_last_free[lang], /\{a\}\/\{t\}/);
    assert.match(i18n.ev_site_operating[lang], /\{ago\}/);
    assert.match(i18n.ev_site_repair[lang], /\{ago\}/);
    assert.ok(i18n.ev_marked_retired[lang]);
}

const kaunas = {address: "Veiverių g. 171, Kaunas", city: "Kaunas"};
assert.equal(context.evAddress(kaunas), kaunas.address);
assert.doesNotMatch(decodeURIComponent(context.evNav(kaunas)), /Kaunas, Kaunas/);
assert.equal(context.evAddress({address: "Studentų g. 47, Vilnius, Lithuania", city: "Vilnius"}),
    "Studentų g. 47, Vilnius, Lithuania");
assert.equal(context.evAddress({address: "Vaitkaus g. 13", city: "Vilnius"}), "Vaitkaus g. 13, Vilnius");
assert.equal(context.evAddress({city: "Vilnius"}), "");
assert.equal(context.evAddress({address: "Ežero gatvę 3, 65383, Lithuania", city: "undefined"}),
    "Ežero gatvę 3, 65383, Lithuania");
for (const site of [
    {address: "Marijampole", city: "Marijampole", lat: 54.475761, lon: 23.221737},
    {address: "31217, Lithuania", city: "Utena County", lat: 55.601826, lon: 26.560436},
]) {
    const directions = context.evNav(site);
    assert.ok(directions.includes("destination=" + site.lat + "," + site.lon));
    assert.ok(directions.includes("?ll=" + site.lat + "," + site.lon + "&navigate=yes"));
}
assert.match(decodeURIComponent(context.evNav({address: "Dominikonų, 12", city: "Raseiniai"})),
    /destination=Dominikonų, 12, Raseiniai/);

// The street on the card can be absent from the operator and location names.
const pervaza = {lat: 55.745173, lon: 24.371571, name: "Pervaža Hotel | Inbalance grid",
    operator: "In Balance grid, UAB", address: "Smėlynės str. 112", city: "Panevėžys"};
const architektu = {lat: 54.68012, lon: 25.215875, name: "Architektų 111, Vilnius | Vilniaus Apšvietimas | Inbalance grid",
    operator: "In Balance grid, UAB", address: "Architektų g. 111", city: "Vilnius"};
context.EV.chargers = [pervaza, architektu];
for (const query of ["Smėlynės str. 112", " PANEVĖŽYS ", context.evAddress(pervaza), "Pervaža Hotel"]) {
    search.value = query;
    assert.deepEqual(Array.from(context.getChargers()), [pervaza], query);
}
search.value = "Architektų g. 111";
assert.deepEqual(Array.from(context.getChargers()), [architektu]);
search.value = "In Balance grid";
assert.equal(context.getChargers().length, 2);
search.value = "";

// Two real versions of the same connectors at Taikos pr. 80, Visaginas.
async function checkReload() {
    const snapshot = (generated, price_kwh) => ({
        generated, count: 1, chargers: [{ocpi_id: "3186", lat: 55.594741, lon: 26.4526,
            connectors: [{standard: "Type 2", power_kw: 22, price_kwh, count: 2}]}],
    });
    const first = snapshot("2026-12-17T06:13:49Z", .348);
    const second = snapshot("2026-12-17T08:14:09Z", .384);
    let response = first, requests = 0, clock = Date.parse(first.generated);
    const env = vm.createContext({
        EV: {chargers: []}, DATA: {stations: []}, Date: {now: () => clock, parse: Date.parse},
        fetchTimeout: () => undefined,
        fetch: async () => {
            requests++;
            if (response instanceof Error) throw response;
            return {ok: !!response, json: async () => response};
        },
    });
    vm.runInContext(app.slice(app.indexOf("let _evChecked"), app.indexOf("// --- EV charging mode")), env);
    await Promise.all([env.ensureEvLoaded(), env.ensureEvLoaded()]);
    assert.equal(requests, 1);
    assert.equal(env.EV, first);
    clock += 599999;
    await env.ensureEvLoaded();
    assert.equal(requests, 1);
    clock = Date.parse(second.generated);
    for (response of [null, new Error("offline"), {...second, chargers: []}, {...second, count: 2},
                      {...second, chargers: [null]},
                      {...second, generated: "invalid"}]) {
        await env.ensureEvLoaded();
        assert.equal(env.EV, first);
    }
    response = second;
    await env.ensureEvLoaded();
    assert.equal(env.EV, second);
    clock += 600000;
    response = first;
    await env.ensureEvLoaded();
    assert.equal(env.EV, second);
    assert.equal(requests, 9);
}
checkReload().catch(e => { console.error(e); process.exitCode = 1; });

async function checkOccupancy() {
    // The operator check at Raseiniai changed from two to one free socket.
    const clock0 = Date.parse("2026-12-17T11:41:11Z");
    let clock = clock0, next, due, statusCalls = 0, renders = 0;
    class Clock extends Date { static now() { return clock; } }
    const row = {ocpi_id: "1917", operator: "Enefit, UAB"};
    const via = {a: 2, t: 2, s: "available", m: 2674};
    const direct = {a: 1, s: "available", checked: clock0};
    let status = {1917: {...via, enefit: direct}};
    const env = vm.createContext({
        Date: Clock, EV_STATUS: {}, REPORT_API: "https://kk-reports.fuelis.workers.dev",
        view: "map", fuelType: "ev", document: {hidden: false},
        renderMapEv: preserve => { assert.equal(preserve, true); renders++; },
        fetchTimeout: () => undefined, t: context.t, esc: context.esc, escAttr: context.esc,
        setTimeout: (f, delay) => { next = f; due = clock + delay; return 1; },
        clearTimeout: () => { next = undefined; },
        fetch: async url => {
            if (url.endsWith("/ev-status")) {
                statusCalls++;
                return {ok: !!status, json: async () => status};
            }
            return {ok: true, json: async () => ({})};
        },
    });
    vm.runInContext(app.slice(app.indexOf("const EV_POLL_MS"), app.indexOf("// Latest user complaint")), env);
    await Promise.all([env.loadEvStatus(), env.loadEvStatus()]);
    assert.equal(statusCalls, 1);
    assert.equal(renders, 1);
    assert.equal(env.evStatus(row).a, 1);
    assert.equal(env.evStatus(row).viaAge, 2674);
    assert.match(env.evStatusBadge(row), /Laisva 1\/2.*account\.enefitvolt\.com/);
    assert.equal(env.EV_STATUS[1917].a, 2);
    env.EV_STATUS[3703] = {s: "down", a: 0, t: 1, m: 1520};
    assert.match(env.evStatusBadge({...lamp, ocpi_id: "3703"}), /Neprieinama.*ev-stale.*Via Lietuva.*Inbalance/);
    const ig = {operator: "Ignitis, UAB", ocpi_id: "441", source: "vialietuva-ocpi",
        sockets: 2, ignitis_service: "in_operation"};
    const health = {live: true, last_success_utc: new Date(clock - 300000).toISOString()};
    const sources = {ignitis: health, ocpi: health};
    env.EV = {source_health: sources};
    env.EV_STATUS[441] = {a: 2, t: 2, s: "available", m: 2891};
    env.EV_STATUS[15841] = {a: 0, t: 2, s: "down", m: 18902};
    const repair = {...ig, ocpi_id: "15841", ignitis_service: "under_repair"};
    assert.match(env.evStatusBadge(ig), /ev-unknown.*Buvo laisva 2\/2.*ev-stale.*Laiko žyma prieš 2 d.*Ignitis ON.*veikė prieš 5 min.*nežinomas/);
    assert.match(env.evStatusBadge(repair), /Neveikia.*ev-stale.*remontuojama prieš 5 min/);
    assert.equal(env.evStatus(ig).m, 2891);
    for (const change of [{sockets: 1}, {source: "osm"}, {operator: "Enefit, UAB"},
                          {ignitis_service: "under_repair"}, {ignitis_service: "missing"}]) {
        assert.doesNotMatch(env.evStatusBadge({...ig, ...change}), /veikė|remontuojama|ev-available/);
    }
    for (const rejected of [null, {...health, live: false}, {...health, last_success_utc: "bad"},
        {live: true, last_success_utc: new Date(clock + 1).toISOString()},
        {live: true, last_success_utc: new Date(clock - 86400000).toISOString()}]) {
        for (const pair of [{ignitis: rejected, ocpi: rejected}, {...sources, ocpi: rejected}]) {
            env.EV.source_health = pair;
            assert.doesNotMatch(env.evStatusBadge(ig), /veikė|ev-available/);
            assert.doesNotMatch(env.evStatusBadge(repair), /remontuojama/);
        }
    }
    env.EV.source_health = sources;
    env.EV_STATUS[441].m = 1440;
    assert.match(env.evStatusBadge(ig), /ev-available.*Laisva 2\/2/);
    assert.doesNotMatch(env.evStatusBadge(ig), /veikė|ev-stale/);
    const retired = {...ig, name: "Triušiukų slėnis (decommissioned)", ignitis_service: undefined};
    assert.match(env.evStatusLabel({s: "down", t: 2, m: 21811}, retired), /Pažymėta kaip uždaryta/);
    assert.doesNotMatch(env.evStatusLabel({s: "down", t: 2, m: 1}, retired), /uždaryta/);
    assert.equal(due, clock0 + 180000);
    clock += 30000;
    await env.loadEvStatus();
    assert.equal(statusCalls, 1);
    assert.equal(due, clock0 + 180000);
    clock = due;
    status = {1917: via};
    await next();
    assert.equal(statusCalls, 2);
    assert.match(env.evStatusBadge(row), /ev-stale/);
    env.document.hidden = true;
    clock = due;
    await next();
    assert.equal(next, undefined);
    assert.equal(statusCalls, 2);
    env.document.hidden = false;
    env.fuelType = "diesel";
    await env.loadEvStatus();
    assert.equal(statusCalls, 2);
    env.fuelType = "ev";
    for (const bad of [direct, {...direct, a: 3, checked: clock}, {...direct, s: "busy", checked: clock}]) {
        clock += 180000;
        status = {1917: {...via, enefit: bad}};
        await env.loadEvStatus();
        assert.equal(env.evStatus(row).a, 2);
        assert.match(env.evStatusBadge(row), /ev-stale/);
    }
    clock = due;
    status = null;
    await next();
    assert.equal(env.evStatus(row), null);
    assert.equal(due, clock + 60000);
}
checkOccupancy().catch(e => { console.error(e); process.exitCode = 1; });
