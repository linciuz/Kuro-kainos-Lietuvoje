// Public FSCC map data captured on 2026-12-17, reduced to directory fields.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { test } = require("node:test");
const { gunzipSync } = require("node:zlib");
const code = fs.readFileSync(require.resolve("../worker/report-worker.js"));
const fixture = fs.readFileSync(require.resolve("./fixtures/fscc_directories_20261217.json.gz"));
const orig = JSON.parse(gunzipSync(fixture));

test("refresh both directories without interrupting the existing price dispatch", async t => {
    const worker = (await import("data:text/javascript;base64," + code.toString("base64"))).default;
    const store = new Map(), writes = [], jobs = [];
    const env = {
        REPORTS: {
            get: async (key, type) => type === "json" ? JSON.parse(store.get(key) || "null") : store.get(key),
            put: async (key, value) => store.set(key, value)
        },
        GH_TOKEN: "offline-test-only"
    };
    const ctx = { waitUntil: p => jobs.push(p) };
    global.caches = { default: {
        match: async req => new URL(req.url).pathname === "/__poke-guard" ? new Response() : undefined,
        put: async req => writes.push(req.url)
    } };
    t.after(() => { delete global.caches; });
    let feeds = orig, calls = [], dispatches = [];
    t.mock.method(global, "fetch", async (input, params) => {
        const url = new URL(input);
        if (url.hostname === "mobileapi.fscc.lt") {
            calls.push([url.pathname + url.search, params.redirect]);
            const feed = feeds[url.pathname.split("/")[1]];
            if (feed instanceof Error) throw feed;
            if (typeof feed === "number") return new Response(null, {status: feed});
            return Response.json(feed.data ? {
                ...feed, data: feed.data.map(r => ({...r, unrelated: true}))
            } : feed);
        }
        if (url.hostname === "www.viada.lt") return new Response(null, {status: 403});
        if (url.hostname === "api.github.com") {
            dispatches.push([params.method, JSON.parse(params.body).ref]);
            return new Response(null, {status: 204});
        }
        throw Error("unexpected URL");
    });
    async function run(at, expected) {
        calls = [];
        dispatches = [];
        await worker.scheduled({scheduledTime: Date.parse(at)}, env, ctx);
        await Promise.all(jobs.splice(0));
        assert.deepEqual(calls.sort(), expected.map(s => ["/" + s + "/api/stations?pageSize=500", "manual"]));
        assert.deepEqual(dispatches, at.startsWith("2026-12-19") ? [] : [["POST", "main"]]);
    }
    async function route(slug) {
        const req = new Request("https://kk-reports.fuelis.workers.dev/directories/" + slug);
        const response = await worker.fetch(req, env, ctx);
        await Promise.all(jobs.splice(0));
        return response;
    }

    await run("2026-12-19T11:30Z", []); // Saturday
    await run("2026-12-17T10:30Z", []);
    await run("2026-12-17T11:30Z", ["bp", "viadalt"]);
    for (const slug of Object.keys(orig)) {
        const r = await route(slug + "?param=1");
        assert.equal(r.status, 200);
        const o = await r.json();
        assert.equal(o.status, "ok");
        assert.equal(o.fetched_utc, o.checked_utc);
        assert.equal(o.total, orig[slug].total);
        assert.deepEqual(o.data, orig[slug].data); // no extra fields
        assert.equal(writes.at(-1), "https://kk-reports.fuelis.workers.dev/__kv/directory:" + slug);
    }
    await run("2026-12-17T12:00Z", []); // avoid redundant downloads
    for (const failure of [
        302, 403, 503, new Error("timeout"), {}, orig.viadalt,
        {...orig.bp, data: orig.bp.data.slice(1)},
        {...orig.bp, data: orig.bp.data.map((s, i) => i === 1 ? orig.bp.data[0] : s)}
    ]) {
        const old = await env.REPORTS.get("directory:bp", "json");
        old.checked_utc = "2026-01-01T00:00:00Z";
        await env.REPORTS.put("directory:bp", JSON.stringify(old));
        feeds = {bp: failure};
        await run("2026-12-17T04:00Z", ["bp"]);
        const now = await env.REPORTS.get("directory:bp", "json");
        assert.equal(now.fetched_utc, old.fetched_utc);
        assert.deepEqual(now.data, old.data);
        assert.notEqual(now.status, "ok");
    }
    const before = writes.length;
    for (const slug of ["bad", "viadalt/", "bp/anything", "constructor"]) {
        assert.equal((await route(slug)).status, 404);
    }
    assert.equal(writes.length, before);
});
