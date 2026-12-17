// Reduced Via Lietuva responses from 2026-12-17. The source paginates before
// grouping charging points into locations, so a full page can look short.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const kaunas = { id: 3402, evses: [
    { uid: 18765, status: "AVAILABLE", last_updated: "2026-12-16T21:03:41" },
    { uid: 18766, status: "AVAILABLE", last_updated: "2026-12-16T21:03:41" },
] };
const vaitkaus = { id: 4179, evses: [
    { uid: 72102, status: "REMOVED", last_updated: "2026-12-17T11:03:16" },
    { uid: 72339, status: "OUTOFORDER", last_updated: "2026-11-25T02:56:17" },
] };
const eldrive = { id: 15849, evses: [
    { uid: 72329, status: "AVAILABLE", last_updated: "2026-12-16T21:06:44" },
    { uid: 72330, status: "AVAILABLE", last_updated: "2026-12-16T21:06:44" },
] };

const source = require("node:fs").readFileSync(require.resolve("../worker/report-worker.js"));
const moduleUrl = "data:text/javascript;base64," + source.toString("base64");

async function replay(t, pages, headers = {}) {
    const worker = (await import(moduleUrl)).default;
    const offsets = [], writes = [];
    global.caches = { default: {
        match: async req => new URL(req.url).pathname === "/__poke-guard" ? new Response() : undefined,
        put: async (req, res) => writes.push(req.url)
    } };
    t.after(() => { delete global.caches; });
    t.mock.method(global, "fetch", async url => {
        const q = new URL(url).searchParams;
        const offset = Number(q.get("offset"));
        offsets.push(offset);
        const data = pages[offset];
        if (!data) return new Response(null, {status: 503});
        return Response.json({status_code: 1000, data}, {headers: {"X-Total-Count": "3333", ...headers}});
    });
    const res = await worker.fetch(new Request("https://example.org/ev-status"), {}, {waitUntil() {}});
    return { res, offsets, writes };
}

test("short pages advance by the requested limit and repeated EVSEs count once", async t => {
    const { res, offsets, writes } = await replay(t, {
        0: [kaunas], 1000: [kaunas], 2000: [vaitkaus], 3000: [eldrive]
    });
    assert.deepEqual(offsets, [0, 1000, 2000, 3000]);
    assert.equal(res.status, 200);
    const sites = await res.json();
    assert.deepEqual(Object.entries(sites).map(([id, v]) => [id, v.a, v.t, v.s]), [
        ["3402", 2, 2, "available"], ["4179", 0, 1, "down"], ["15849", 2, 2, "available"]
    ]);
    assert.equal(writes.length, 1);
});

test("a missing page cannot populate the live cache with a partial response", async t => {
    const { res, writes } = await replay(t, {0: [kaunas], 2000: [vaitkaus], 3000: [eldrive]});
    assert.equal(res.status, 503);
    assert.equal(writes.length, 0);
});

test("a server page cap, newer readings, and same-time conflicts", async t => {
    // Two pairs of observations in the 10:57 and 11:03 Vilnius downloads.
    const first = [
        {id: 258, evses: [{uid: 12032, status: "CHARGING", last_updated: "2026-12-17T10:51:14"}]},
        {id: 379, evses: [{uid: 68891, status: "AVAILABLE", last_updated: "2026-12-17T08:12:01"}]}
    ];
    const second = [
        {id: 258, evses: [{uid: 12032, status: "AVAILABLE", last_updated: "2026-12-17T10:52:03"}]},
        {id: 379, evses: [{uid: 68891, status: "CHARGING", last_updated: "2026-12-17T08:12:01"}]}
    ];
    const { res, offsets } = await replay(t, {0: second, 500: first}, {"X-Total-Count": "866", "X-Limit": "500"});
    assert.deepEqual(offsets, [0, 500]);
    const sites = await res.json();
    assert.deepEqual([sites[258].a, sites[258].t, sites[258].s], [1, 1, "available"]);
    assert.deepEqual([sites[379].a, sites[379].t, sites[379].s], [0, 1, "unknown"]);
});

// Captures from Via Lietuva at 10:18 UTC and Enefit's public map at 11:41
// UTC on 2026-12-17. One Raseiniai socket started charging in between.
const { gunzipSync } = require("node:zlib");
const ene = JSON.parse(gunzipSync(require("node:fs").readFileSync(
    require.resolve("./fixtures/ene_lietuva_20261217.json.gz"))));

test("an operator supplement retains the original event age and requires full site identity", async t => {
    const worker = (await import(moduleUrl)).default;
    const writes = [], requests = [];
    global.caches = { default: {
        match: async req => new URL(req.url).pathname === "/__poke-guard" ? new Response() : undefined,
        put: async req => writes.push(req.url)
    } };
    t.after(() => { delete global.caches; });
    const ocpi = structuredClone(ene.ocpi);
    let response;
    t.mock.method(global, "fetch", async (url, opts) => {
        if (new URL(url).hostname === "ev.vialietuva.lt")
            return Response.json({status_code: 1000, data: ocpi}, {headers: {"X-Total-Count": String(ocpi.length)}});
        requests.push([url, opts.method, JSON.parse(opts.body).filterByIds]);
        return response();
    });
    async function read() {
        const res = await worker.fetch(new Request("https://example.org/ev-status"), {}, {waitUntil() {}});
        assert.equal(res.status, 200);
        return res.json();
    }
    response = () => Response.json(ene);
    const out = await read();
    assert.equal(requests.length, 1);
    const [url, method, ids] = requests[0];
    assert.equal(url, "https://account.enefitvolt.com/stationFacade/findStationsByIds");
    assert.equal(method, "POST");
    assert.deepEqual(ids.sort(), ene.data.map(v => v.id).sort());
    assert.equal(Object.keys(out).length, 16);
    assert.equal(Object.values(out).reduce((n, o) => n + o.t, 0), 66);
    assert.equal(Object.values(out).reduce((n, o) => n + o.enefit.a, 0), 59);
    assert.equal(out[1917].a, 2);
    assert.equal(out[1917].enefit.a, 1);
    assert.equal(out[1921].enefit.a, 4);
    assert.ok(out[1917].m > 1440 && out[1917].enefit.checked > 0);
    for (response of [
        () => { throw Error("timeout"); },
        () => new Response(null, {status: 403}),
        () => Response.json({...ene, data: ene.data.slice(1)}),
        () => Response.json({...ene, success: false}),
        () => Response.json({...ene, data: ene.data.map((s, i) => i === 1 ? ene.data[0] : s)})
    ]) {
        const fallback = await read();
        assert.equal(fallback[1917].a, 2);
        assert.equal(fallback[1917].enefit, undefined);
        assert.equal(Object.keys(fallback).length, 16);
    }
    for (const change of [
        r => r.latitude = ene.data.find(s => s.caption === "CH10018").latitude,
        r => r.caption = "CH10018",
        r => r.stationSockets.pop(),
        r => r.stationSockets[1] = r.stationSockets[0],
        r => r.stationSockets[0].reserved = true,
        r => r.inMaintenance = true,
        r => r.siteStationAccessLevel = null
    ]) {
        const modified = structuredClone(ene);
        change(modified.data.find(s => s.caption === "CH10176"));
        response = () => Response.json(modified);
        const snapshot = await read();
        assert.equal(snapshot[1917].enefit, undefined);
        assert.equal(snapshot[1921].enefit.a, 4);
    }
    const before = requests.length;
    for (const site of ocpi) site.last_updated = new Date().toLocaleString("sv-SE", {timeZone: "Europe/Vilnius"}).replace(" ", "T");
    assert.equal((await read())[1917].enefit, undefined);
    assert.equal(requests.length, before);
});
