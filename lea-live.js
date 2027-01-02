// Public LEA map overlay. Keep the dated publication and the curated station
// directory intact. No coordinates, preferences, credentials or searches leave the app.
const LeaLive = (() => {
    "use strict";
    const URL = "https://api-degalukainos.ena.lt/api/v1/public/prices/latest";
    const FUELS = { benzinas_95: "petrol95", dyzelinas: "diesel", snd: "lpg" };
    const minute = 60000;
    const vilnius = new Intl.DateTimeFormat("sv-SE", {
        timeZone: "Europe/Vilnius", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"
    });
    function clock(ms) {
        return vilnius.format(ms).replace(" ", "T");
    }

    // LEA supplies Vilnius wall time, even to visitors in other time zones.
    // Prefer the first occurrence of an ambiguous autumn hour, as in price_engine.
    function timestamp(raw) {
        if (typeof raw !== "string" ||
            !/^\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?$/.test(raw))
            throw Error("Invalid LEA timestamp");
        const iso = raw.replace(" ", "T");
        const explicit = /(?:Z|[+-]\d\d:\d\d)$/.test(iso);
        const wall = iso.slice(0, 16) + (iso[16] === ":" ? iso.slice(16, 19) : ":00");
        const base = Date.parse(wall + "Z");
        if (!Number.isFinite(base) || new Date(base).toISOString().slice(0, 19) !== wall)
            throw Error("Invalid LEA date");
        for (const zone of ["+03:00", "+02:00"]) {
            const ms = Date.parse(explicit ? iso : iso + zone);
            if (!Number.isFinite(ms)) break;
            const local = clock(ms);
            if ((explicit || local === wall) && Date.parse(local + zone) === Math.floor(ms / 1000) * 1000)
                return { ms, stamp: local + zone };
        }
        throw Error("Invalid LEA local time");
    }

    function identity(network, address, municipality) {
        // Use the source identity only. Display names, station aliases and
        // corrected map positions never participate in a price match.
        const fields = [network, address, municipality].map(s => s.trim());
        if (!fields.every(Boolean)) throw Error("Incomplete LEA identity");
        return JSON.stringify(fields);
    }

    // Validate the entire response before touching any displayed price. In
    // particular, a partial *publication* may be useful, a paginated map isn't.
    function parseMap(payload, now) {
        const rows = payload.data;
        if (!Array.isArray(rows) || rows.length < 500 || payload.next_page_url ||
            payload.links?.next || payload.meta?.last_page > 1) throw Error("Incomplete LEA map");
        const map = new Map(), areas = new Set(), times = new Map();
        let reported = 0, rejected = 0;
        for (const row of rows) {
            const key = identity(row.company.name, row.address, row.municipality);
            const prices = row.prices, declared = row.fuel_types;
            if (map.has(key) || !Array.isArray(declared) || !declared.every(f => typeof f === "string")
                || !prices || typeof prices !== "object" || Array.isArray(prices))
                throw Error("Invalid or duplicate LEA station");
            const quotes = {};
            for (const [code, fuel] of Object.entries(FUELS)) {
                if (!declared.includes(code)) continue; // LEA can retain a removed fuel's old quote
                areas.add(row.municipality.trim());
                const item = prices[code];
                if (item == null || item.price === null) continue;
                reported++;
                if (!Number.isFinite(item.price) || item.price <= 0.3 || item.price >= 3.5) {
                    rejected++;
                    continue;
                }
                const raw = item.submitted_at;
                if (!times.has(raw)) {
                    try { times.set(raw, timestamp(raw)); }
                    catch (_) { times.set(raw, null); }
                }
                const time = times.get(raw);
                if (!time || time.ms > now) {
                    rejected++;
                    continue;
                }
                quotes[fuel] = { ...time, price: item.price };
            }
            map.set(key, quotes);
        }
        if (areas.size < 55) throw Error("Incomplete LEA coverage");
        // Same budget as the importer: one bad report, or 1% for larger maps.
        if (rejected > Math.max(1, Math.floor(reported / 100))) throw Error("Too many invalid LEA quotes");
        map.rejected = rejected;
        return map;
    }

    function merge(data, map, allowCorrections) {
        const matches = [], seen = new Set();
        for (const s of data.stations) {
            if (!s.network || !s.address || !s.municipality) continue;
            const key = identity(s.network, s.address, s.municipality);
            if (!map.has(key)) continue;
            if (seen.has(key)) throw Error("Ambiguous Fuelis station");
            seen.add(key);
            matches.push([s, map.get(key)]);
        }
        if (matches.length < 500 || !data.summary) throw Error("LEA directory mismatch");
        const changed = new Set();
        let accepted = 0, priced = 0;
        for (const [s, quotes] of matches) {
            const stamps = {}, updates = {};
            let current = false;
            for (const fuel of Object.values(FUELS)) {
                if (s[fuel] != null) stamps[fuel] = s.fuel_updated?.[fuel] || s.price_updated;
                const q = quotes[fuel];
                if (!q || q.stamp.slice(0, 10) < data.updated) continue;
                const old = Date.parse(stamps[fuel]);
                if (old > q.ms) {
                    // LEA sometimes replaces the 10:00 snapshot stamp with
                    // the earlier submission time for the very same price.
                    if (s[fuel] === q.price) current = true;
                    continue;
                }
                current = true;
                if (old === q.ms && (!allowCorrections || q.price === s[fuel] ||
                    !["portal", "sharepoint"].includes(s.price_src))) continue;
                updates[fuel] = q;
            }
            if (current) priced++;
            const keys = Object.keys(updates);
            if (!keys.length) continue;
            // Keep the operator label until every operator price can be replaced.
            if (s.price_src === "saurida" && Object.keys(stamps).some(f => !updates[f])) continue;
            for (const f of keys) {
                s[f] = updates[f].price;
                if (!Array.isArray(s.fuels)) s.fuels = [];
                if (!s.fuels.includes(f)) s.fuels.push(f);
                stamps[f] = updates[f].stamp;
                changed.add(f);
                accepted++;
            }
            const values = Object.values(stamps).filter(Boolean);
            s.price_src = "portal";
            s.price_updated = values.reduce((a, b) => Date.parse(a) > Date.parse(b) ? a : b);
            if (new Set(Object.values(stamps)).size > 1) s.fuel_updated = stamps;
            else delete s.fuel_updated;
            delete s.no_price;
            delete s.price_time;
            delete s.price_intraday;
        }
        if (!priced) throw Error("No usable LEA quotes");
        for (const fuel of changed) {
            const prices = data.stations.map(s => s[fuel]).filter(Number.isFinite);
            const avg = prices.reduce((a, b) => a + b, 0) / prices.length;
            data.summary[fuel] = { min: Math.min(...prices), max: Math.max(...prices),
                avg: Number(avg.toFixed(3)), count: prices.length };
        }
        return { changed, accepted, matched: matches.length, priced, rejected: map.rejected || 0 };
    }

    const cacheKey = "./data/lea-live-v1.json", lock = "fuelis-lea-live-v1";

    // One foreground request per minute, shared across tabs when Web Locks
    // and storage are available. The HTTP cache handles ETags and 304 responses.
    function create({ active, data, render, cacheName, read, write, timeout }) {
        let timer, pending, last, state = {}, appliedTo, appliedAt, deferred;
        function announce(result) {
            if (!active()) {
                if (result?.changed.size) deferred = result;
                return;
            }
            render(result);
        }
        function meta() {
            const saved = read(lock, {});
            return saved?.until > (state.until || 0) && saved.until <= Date.now() + 86400000
                ? saved : state;
        }
        function remember(value) {
            state = value;
            write(lock, value);
        }
        function apply(raw, checked, current) {
            const target = data();
            if (target === appliedTo && raw === last?.raw && appliedAt === checked)
                return { changed: new Set(), priced: last.priced, rejected: last.rejected };
            const map = parseMap(JSON.parse(raw), Math.min(checked, Date.now()));
            const result = merge(target, map, current);
            appliedTo = target;
            appliedAt = checked;
            return result;
        }
        async function restore() {
            const info = meta();
            let saved = last;
            if (info.checked && info.snapshot && info.checked !== saved?.checked) {
                try {
                    const response = await caches.match(cacheKey, { cacheName });
                    if (response && Number(response.headers.get("X-Fuelis-Snapshot")) === info.snapshot)
                        saved = { raw: await response.text(), checked: info.checked, snapshot: info.snapshot };
                } catch (_) {} // Cache Storage is optional in private browsing.
            }
            if (!saved || saved.checked > Date.now() || Date.now() - saved.checked > 86400000) return;
            try {
                // A successful check shared this minute is still live. Never
                // replay equal-time corrections over a newer published backup.
                const current = !info.failures && saved.checked === info.checked &&
                    saved.snapshot === info.snapshot && Date.now() < saved.checked + minute &&
                    saved.checked > Date.parse(data().price_engine?.resolved_utc);
                const result = apply(saved.raw, saved.checked, current);
                last = { ...saved, priced: result.priced, rejected: result.rejected };
                return result;
            } catch (_) {} // The directory or the feed format may have changed.
        }
        async function check() {
            if (!active()) return;
            const prev = meta();
            let result;
            if (Date.now() < prev.until || navigator.onLine === false || appliedTo !== data()) {
                result = await restore();
                if ((Date.now() < prev.until && (prev.failures || (result && last.checked === prev.checked))) || navigator.onLine === false || !active()) {
                    state = prev;
                    announce(result);
                    return;
                }
            }
            let response;
            try {
                response = await fetch(URL, { cache: "no-cache", credentials: "omit",
                    referrerPolicy: "no-referrer", signal: timeout(12000) });
                if (!response.ok) throw Error("LEA HTTP " + response.status);
                const raw = await response.text();
                const checked = Date.now();
                const fresh = apply(raw, checked, true);
                if (result) for (const fuel of result.changed) fresh.changed.add(fuel);
                result = fresh;
                let snapshot = last?.snapshot;
                if (raw !== last?.raw || !snapshot || snapshot !== prev.snapshot) {
                    snapshot = null;
                    try {
                        const cache = await caches.open(cacheName);
                        await cache.put(cacheKey, new Response(raw, { headers: {
                            "Content-Type": "application/json", "X-Fuelis-Snapshot": String(checked)
                        } }));
                        snapshot = checked;
                    } catch (_) {}
                }
                last = { raw, checked, snapshot, priced: result.priced, rejected: result.rejected };
                remember({ checked, snapshot, until: checked + minute });
            } catch (_) {
                // A failed check must never delete the last valid map, pretend
                // the directory is fresh, or start a tight retry loop.
                const failures = (prev.failures || 0) + 1;
                const retry = response?.headers?.get("Retry-After");
                const delay = retry && /^\d+$/.test(retry) ? Number(retry) * 1000 : Date.parse(retry || "") - Date.now();
                const backoff = Math.min(15, 2 ** (failures - 1)) * minute;
                remember({ checked: prev.checked, snapshot: prev.snapshot, failures, until: Date.now() +
                    Math.max(backoff, response?.status === 429 ? 5 * minute : 0, delay || 0) });
            }
            announce(result);
        }
        function sync() {
            clearTimeout(timer);
            if (!active()) return;
            if (deferred) { render(deferred); deferred = null; }
            if (pending) return pending;
            // Do not repeatedly parse or repaint when the user changes fuel.
            const next = meta();
            if (appliedTo === data() && appliedAt === next.checked && state.until === next.until && next.until > Date.now()) {
                schedule();
                return;
            }
            pending = (navigator.locks ? navigator.locks.request(lock, check).catch(() => {
                if (!state.until || state.until <= Date.now()) return check();
            }) : check())
                .finally(() => { pending = null; schedule(); });
            return pending;
        }
        function schedule() {
            clearTimeout(timer);
            if (active() && navigator.onLine !== false)
                timer = setTimeout(sync, Math.max(1000, (meta().until || 0) - Date.now()));
        }
        function status() {
            if (navigator.onLine === false || state.failures || state.until < Date.now() - minute) return { failed: true };
            if (!last || appliedTo !== data() || last.checked !== state.checked) return null;
            return { time: clock(last.checked).slice(0, 16).replace("T", " "), partial: last.priced < 500 || last.rejected > 0 };
        }
        return { sync, status, restore };
    }
    return { create, parseMap, merge, timestamp };
})();
if (typeof module !== "undefined" && module.exports) module.exports = LeaLive;
