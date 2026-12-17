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
