// Exercise the real Worker with the three schedules in worker/wrangler.toml.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { readFileSync } = require("node:fs");
const source = readFileSync(require.resolve("../worker/report-worker.js"));
const moduleUrl = "data:text/javascript;base64," + source.toString("base64");

test("full weekday checks and hourly LEA reports cover every day including Friday and Sunday", async t => {
    const worker = (await import(moduleUrl)).default;
    const posts = [], probes = [], outcomes = [];
    t.mock.method(global, "fetch", async (url, opts) => {
        if (new URL(url).hostname === "www.viada.lt") {
            probes.push(url);
            return new Response(null, {status: 503});
        }
        posts.push([url, opts.method, JSON.parse(opts.body)]);
        return new Response(null, {status: 204});
    });
    const env = {
        GH_TOKEN: "offline",
        REPORTS: {put: async (key, value) => {
            if (key === "last_poke") outcomes.push(JSON.parse(value));
        }},
    };
    const target = "https://api.github.com/repos/linciuz/Kuro-kainos-Lietuvoje/actions/workflows/update-prices.yml/dispatches";
    const hours = [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 22];
    for (let day = 21; day <= 27; ++day) { // Monday through Sunday, December 2026
        let full = 0, lea = 0;
        for (const hour of hours) {
            const minutes = hour >= 6 && hour < 12 ? [0, 15, 30, 45] : [0];
            for (const minute of minutes) {
                posts.length = probes.length = outcomes.length = 0;
                const pending = [];
                const scheduledTime = Date.UTC(2026, 11, day, hour, minute);
                await worker.scheduled({scheduledTime}, env, {waitUntil: p => pending.push(p)});
                await Promise.all(pending);
                const weekend = day >= 26;
                if (weekend && (minute || hour < 6 || hour === 22)) {
                    assert.equal(posts.length + probes.length + outcomes.length, 0);
                    continue;
                }
                const reportOnly = weekend || (hour > 12 && hour < 22);
                const body = {ref: "main"};
                if (reportOnly) {
                    ++lea;
                    body.inputs = {lea_only: true};
                    assert.equal(probes.length, 0);
                } else {
                    ++full;
                    assert.ok(probes.length > 0);
                }
                assert.deepEqual(posts, [[target, "POST", body]], new Date(scheduledTime).toISOString());
                assert.equal(outcomes.length, 1);
                assert.equal(outcomes[0].source, reportOnly ? "cron-lea" : "cron");
                assert.equal(outcomes[0].status, 204);
            }
        }
        assert.deepEqual([full, lea], day < 26 ? [28, 7] : [0, 14]);
    }
});
