// Compare the browser against the Python pipeline using the same two LEA
// captures. The clock, unavailable responses and timers are controlled locally.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const zlib = require("node:zlib");
const live = require("../lea-live");
const { before, after, now } = JSON.parse(fs.readFileSync(0, "utf8"));
const at = Date.parse(now);
const raw = zlib.gunzipSync(fs.readFileSync(path.join(__dirname, "fixtures/lea-public-20261225.json.gz"))).toString();
const map = live.parseMap(JSON.parse(raw), at);
const fuels = ["petrol95", "diesel", "lpg"];
const key = s => JSON.stringify([s.network, s.address, s.municipality]);
const stamp = (s, f) => s.fuel_updated?.[f] || s.price_updated;
const data = structuredClone(before);
const result = live.merge(data, map, true);
assert.equal(result.accepted, 731);
assert.equal(result.priced, 255);
assert.equal(data.updated, before.updated);
assert.deepEqual(data.summary, after.summary);
const expected = new Map(after.stations.map(s => [key(s), s]));
for (const s of data.stations) {
    const other = expected.get(key(s));
    assert.ok(other);
    for (const f of fuels) {
        assert.equal(s[f], other[f]);
        if (s[f] != null) assert.equal(stamp(s, f), stamp(other, f));
    }
}
assert.equal(live.merge(data, map, true).accepted, 0);
const previous = JSON.parse(zlib.gunzipSync(fs.readFileSync(path.join(__dirname, "fixtures/lea-public-20261216.json.gz"))));
const old = live.parseMap(previous, at);
assert.equal(live.merge(data, old, false).accepted, 0);
assert.throws(() => live.merge({ stations: [] }, map, true));
const duplicate = structuredClone(before);
duplicate.stations.push(...duplicate.stations);
assert.throws(() => live.merge(duplicate, map, true));
assert.deepEqual(duplicate.stations[0], before.stations[0]);

// The same correction seen in the Dec 23 10:01/10:16 UTC captures (see Python test).
const station = data.stations.find(s => s.address === "Pasūduonės k., L.Taunio g. 3, 69331");
const instant = "2026-12-23T10:00:00+02:00";
const petrol = { price: 1.704, ...live.timestamp(instant) };
const diesel = { price: 2.084, ...live.timestamp(instant) };
const replay = new Map([...map.keys()].map(k => [k, {}]));
replay.set(key(station), { petrol95: petrol, diesel });
Object.assign(station, { petrol95: 1.724, diesel: 2.204, lpg: 1.064, price_updated: instant, price_src: "portal" });
delete station.fuel_updated;
assert.equal(live.merge(data, replay, false).accepted, 0);
assert.equal(live.merge(data, replay, true).accepted, 2);
assert.equal(station.diesel, diesel.price);
assert.equal(station.petrol95, petrol.price);
assert.equal(station.lpg, 1.064);
station.price_src = "saurida";
station.petrol95 = 1.724;
assert.equal(live.merge(data, replay, true).accepted, 0);
station.price_updated = before.stations.find(s => key(s) === key(station)).price_updated;
assert.equal(live.merge(data, replay, true).accepted, 0); // Keep the entire operator row.
assert.equal(station.price_src, "saurida");

for (const corrupt of [
    p => p.data.pop() && p.data.splice(0, 500),
    p => p.links = { next: true },
    p => p.meta = { last_page: 2 },
    p => p.data.push(p.data[0]),
    p => p.data.forEach(row => row.municipality = ""),
    p => p.data.at(-1).prices = [],
    p => p.data.at(-1).fuel_types = null
]) {
    const payload = JSON.parse(raw);
    corrupt(payload);
    assert.throws(() => live.parseMap(payload, at));
}
const removed = JSON.parse(raw);
const row = removed.data.find(s => s.prices.dyzelinas?.price);
row.fuel_types = row.fuel_types.filter(f => f !== "dyzelinas");
const rowKey = JSON.stringify([row.company.name, row.address, row.municipality].map(s => s.trim()));
assert.equal(live.parseMap(removed, at).get(rowKey).diesel, undefined);
assert.throws(() => live.parseMap(JSON.parse(raw), Date.parse(instant)), /invalid LEA quotes/); // all in future

// Keep the last valid diesel price and date; petrol at that station still advances.
const linkuvos = s => s.address === "Kaunas, Linkuvos g. 77, 48314";
const prior = before.stations.find(linkuvos);
const current = after.stations.find(linkuvos);
assert.notEqual(prior.diesel, current.diesel);
const broken = JSON.parse(raw);
const prices = broken.data.find(linkuvos).prices;
const valid = prices.dyzelinas;
for (const bad of [false, {}, { ...valid, price: 0 }, { ...valid, price: true }, { ...valid, price: 3.5 },
                   { ...valid, submitted_at: "2026-02-29 12:00:00" }, { ...valid, submitted_at: null },
                   { ...valid, submitted_at: new Date(at + 1000).toISOString() }]) {
    prices.dyzelinas = bad;
    const snapshot = structuredClone(before);
    const checked = live.merge(snapshot, live.parseMap(broken, at), true);
    assert.equal(checked.rejected, 1);
    assert.equal(checked.accepted, 730);
    const kept = snapshot.stations.find(linkuvos);
    assert.equal(kept.diesel, prior.diesel);
    assert.equal(stamp(kept, "diesel"), stamp(prior, "diesel"));
    assert.equal(kept.petrol95, current.petrol95);
    assert.equal(stamp(kept, "petrol95"), stamp(current, "petrol95"));
}
const bulk = JSON.parse(raw);
const reports = bulk.data.flatMap(s => s.fuel_types.map(f => s.prices[f])).filter(q => q?.price);
assert.equal(reports.length, 732);
for (const q of reports.slice(0, 7)) q.price = 0;
assert.equal(live.parseMap(bulk, at).rejected, 7);
reports[7].submitted_at = null;
assert.throws(() => live.parseMap(bulk, at), /invalid LEA quotes/);
assert.equal(live.timestamp("2026-12-23 10:00:00").ms, Date.parse(instant));
assert.equal(live.timestamp("2026-12-23T08:00:00Z").stamp, instant);
assert.equal(live.timestamp("2026-07-01 10:00:00").ms, Date.parse("2026-07-01T07:00:00Z"));
assert.throws(() => live.timestamp("2026-03-29 03:10:00"));
assert.throws(() => live.timestamp("2026-02-29 12:00:00"));
assert.equal(live.timestamp("2026-10-25 03:10:00").ms, Date.parse("2026-10-25T00:10:00Z"));

async function timers() {
    let time = at, visible = true, count = 0, cached, state, code = 200, retry, rendered;
    const timers = new Map();
    const browser = {
        module: { exports: {} }, Date: class extends Date { static now() { return time; } },
        navigator: { onLine: true, locks: { request: async (name, fn) => fn() } },
        clearTimeout: id => timers.delete(id),
        setTimeout: (callback, delay) => { timers.set(callback, delay); return callback; },
        caches: { match: async () => cached?.clone(), open: async () => ({ put: async (_, response) => { cached = response; } }) },
        Response, fetch: async (url, opts) => {
            count++;
            assert.equal(url, "https://api-degalukainos.ena.lt/api/v1/public/prices/latest");
            assert.equal(opts.referrerPolicy, "no-referrer");
            assert.equal(opts.credentials, "omit");
            assert.equal(opts.cache, "no-cache");
            return new Response(code === 200 ? raw : "", { status: code, headers: retry ? { "Retry-After": retry } : {} });
        }
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../lea-live.js"), "utf8"), browser);
    function tab(target) {
        return browser.module.exports.create({
            active: () => visible, data: () => target, read: () => state, write: (_, v) => { state = v; },
            timeout: () => null, cacheName: "fuelis-stations-v1", render: result => { rendered = result; }
        });
    }
    const original = structuredClone(before), a = tab(original);
    await Promise.all([a.sync(), a.sync(), a.sync()]);
    assert.equal(count, 1);
    assert.equal(rendered.accepted, 731);
    assert.equal(a.status().time, "2026-12-25 14:00");
    assert.equal(a.status().partial, true);
    assert.deepEqual([...timers.values()], [60000]);
    const b = tab(structuredClone(before));
    await b.sync();
    assert.equal(count, 1);
    assert.equal(rendered.accepted, 731);
    time += 59999;
    await a.sync();
    assert.equal(count, 1);
    visible = false;
    await a.sync(); await b.sync();
    assert.equal(timers.size, 0);
    time += 1000;
    await a.sync();
    assert.equal(count, 1);
    visible = true;
    code = 429;
    retry = "420";
    const saved = JSON.stringify(original);
    await a.sync();
    await b.sync();
    assert.equal(count, 2);
    assert.equal(a.status().failed, true);
    assert.equal(b.status().failed, true);
    assert.equal(JSON.stringify(original), saved);
    time += 419999;
    await a.sync();
    assert.equal(count, 2);
    time++;
    retry = undefined;
    code = 503;
    await a.sync();
    assert.equal(count, 3);
    assert.equal(state.until - time, 120000);
    assert.equal(JSON.stringify(original), saved);
    time += 120000;
    browser.navigator.onLine = false;
    await a.sync();
    assert.equal(count, 3);
    browser.navigator.onLine = true;
    code = 200;
    await a.sync();
    assert.equal(count, 4);
    assert.equal(a.status().failed, undefined);
    assert.equal(JSON.stringify(original), saved);
    assert.equal(state.until - time, 60000);

    // A user can switch away while LEA is still responding. On return the
    // pending prices must paint once, without another network request.
    time += 60000;
    state = null; cached = null; rendered = null;
    const c = tab(structuredClone(before));
    browser.fetch = async () => { count++; visible = false; return new Response(raw); };
    await c.sync();
    assert.equal(count, 5);
    assert.equal(rendered, null);
    visible = true;
    await c.sync();
    assert.equal(count, 5);
    assert.equal(rendered.accepted, 731);

    // The local storage marker can survive a Cache Storage eviction. Never
    // claim that missing bytes were validated by the successful tab.
    cached = null;
    browser.fetch = async () => { count++; throw Error("offline"); };
    const d = tab(structuredClone(before));
    await d.sync();
    assert.equal(d.status().failed, true);
    assert.equal(count, 6);

    // Same timestamp, different diesel price. Reloads and second tabs use the
    // same valid correction without allowing a replay over a newer backup.
    state = null; cached = null;
    browser.fetch = async () => { count++; return new Response(raw); };
    const backup = structuredClone(after);
    backup.price_engine.resolved_utc = new Date(time - 1000).toISOString();
    backup.stations.find(linkuvos).diesel = prior.diesel;
    for (const delay of [0, 5000]) {
        time += delay;
        const copy = structuredClone(backup), client = tab(copy);
        await client.sync();
        assert.equal(count, 7);
        assert.equal(copy.stations.find(linkuvos).diesel, current.diesel);
        assert.equal(rendered.accepted, 1);
    }
    const newer = structuredClone(backup);
    newer.price_engine.resolved_utc = new Date(time).toISOString();
    await tab(newer).sync();
    assert.equal(newer.stations.find(linkuvos).diesel, prior.diesel);
    assert.equal(count, 7);
    time += 55000;
    await tab(backup).restore();
    assert.equal(backup.stations.find(linkuvos).diesel, prior.diesel);

    // A degraded full-day feed stays partial on a shared check and on
    // revalidation even if its raw bytes have not changed.
    const full = structuredClone(previous);
    full.data.find(linkuvos).prices.dyzelinas.submitted_at = null;
    browser.fetch = async () => { count++; return new Response(JSON.stringify(full)); };
    for (const delay of [0, 1000, 59000]) {
        time += delay;
        const client = tab(structuredClone(before));
        await client.sync();
        assert.equal(client.status().partial, true);
        assert.ok(rendered.priced >= 500);
        assert.equal(rendered.rejected, 1);
    }
    assert.equal(count, 9);
}
timers().then(() => console.log("LEA browser overlay OK")).catch(e => { console.error(e); process.exitCode = 1; });
