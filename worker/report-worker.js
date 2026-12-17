// Kuro Kainos — "report a price" backend (Cloudflare Worker + KV).
// Free tier is plenty (100k reads + 1k writes/day).
//
// Endpoints (CORS open so the GitHub Pages app can call it):
//   GET  /reports         -> { "<stationKey>": { "<fuel>": { price, ts } }, ... }
//   POST /report  {station, fuel, price}  -> stores the user-reported price
//
// stationKey is "network|address|municipality" (built by the app).
// Reports are advisory: the app shows them with a caveat until the next
// official LEA update supersedes them. KV TTL bounds storage to 48h.

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};
const FUELS = ["petrol95", "diesel", "lpg"];
const KEY = "reports";
const MAX_STATIONS = 1000;      // bound the blob size
const TTL = 60 * 60 * 72;       // seconds; 72h so a Friday-evening report survives
                                // the no-LEA weekend until Monday's ~10:00 list
const VISITS_TOTAL = "visits:total";     // all-time visitor counter

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status, headers: { ...CORS, "Content-Type": "application/json" },
  });
}

// Lithuanian calendar day (matches the client's localTodayISO dedup; UTC would
// roll over at 03:00 LT and split a Lithuanian day across two counter buckets).
function vilniusDay() {
  return new Date().toLocaleDateString("sv-SE", { timeZone: "Europe/Vilnius" });
}

// Cheap per-IP write guard via the Cache API (zero KV cost). Returns true if
// this IP already wrote for `tag` within `windowSec` — used to cap KV writes to
// ~unique IPs and blunt a single-IP POST flood draining the 1k/day write quota.
// Cache is per-colo, so it stops the common single-source loop; a CF WAF
// rate-limit rule (dashboard) covers the distributed case.
async function recentlyWrote(ctx, ip, tag, windowSec) {
  const key = new Request("https://guard.local/" + tag + "/" + encodeURIComponent(ip));
  if (await caches.default.match(key)) return true;
  // AWAIT the marker (not waitUntil) so the very next request in a rapid sequence
  // sees it — deferring the put let a sequential burst race straight past it and
  // still drain KV writes.
  await caches.default.put(key, new Response("1", { headers: { "Cache-Control": "max-age=" + windowSec } }));
  return false;
}

// --- Viada promo-page cache (see /proxy/viada route + scheduled()) ----------
// Slugs the cron keeps warm in KV. Mirrors the curated list in
// scripts/fetch_viada_promos.py (STANDING + SEASONAL + the /akcijos/ listing).
const VIADA_SLUGS = [
  "akcijos", "super-treciadieniai", "savaitgaliauk-ir-keliauk",
  "nuolaidu-savaitgaliai", "nuolaidos-su-viada-study-kortele",
  "nuolaidos-su-viada-agro-kortele",
];
const VIADA_TARGET = (slug) => slug === "akcijos"
  ? "https://www.viada.lt/akcijos/"
  : "https://www.viada.lt/akcija/" + slug + "/";
const VIADA_HEADERS = {
  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
  "Accept": "text/html,application/xhtml+xml",
  "Accept-Language": "lt",
};

// Fire the price workflow and record the outcome (see /health). `source` says
// which trigger asked — cron or the traffic dead-man — for diagnosability.
async function dispatchPriceRun(env, source) {
  const rec = { ts: new Date().toISOString(), source, status: null, error: null };
  try {
    if (!env.GH_TOKEN) {
      rec.error = "GH_TOKEN secret not set";
    } else {
      const r = await fetch(
        "https://api.github.com/repos/linciuz/Kuro-kainos-Lietuvoje/actions/workflows/update-prices.yml/dispatches",
        {
          method: "POST",
          headers: {
            "Authorization": "Bearer " + env.GH_TOKEN,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "fuelis-cron-worker",
          },
          body: JSON.stringify({ ref: "main" }),
        },
      );
      rec.status = r.status;   // 204 = accepted; 401/403 = token dead
    }
  } catch (e) {
    rec.error = String(e && e.message || e).slice(0, 120);
  }
  try { await env.REPORTS.put("last_poke", JSON.stringify(rec)); } catch (e) {}
  return rec;
}

// --- traffic-driven dead-man scheduler --------------------------------------
// 2026-07-17: Cloudflare's cron went silent overnight AND GitHub's backup
// crons skipped — nothing ran, nothing alarmed. Third, structurally different
// trigger: ANY app request during the LEA business window may fire the poke
// when the last dispatch is >30 min old. As long as one visitor (or uptime
// bot) opens the app, prices update even with every cron dead.
async function maybeTrafficPoke(env, ctx) {
  const now = new Date();
  const dow = now.getUTCDay();
  const h = now.getUTCHours();
  if (dow === 0 || dow === 6 || h < 4 || h > 13) return;   // Mon-Fri ~07:00-16:59 LT
  // Cheap per-edge debounce so a burst of visitors doesn't stampede KV.
  //
  // MEASURED 2026-08-06: this fired TWICE for the same slot repeatedly —
  // workflow_dispatch pairs landing in the same SECOND (12:44:16, 13:27:58,
  // 13:58:21 UTC; none on a cron minute, so all of them were this function).
  // Classic check-then-act: BOTH guards used to be written only AFTER the work
  // was already under way — the Cache guard in a trailing waitUntil, and
  // last_poke inside dispatchPriceRun after the ~300 ms GitHub POST returned.
  // Two concurrent visitors therefore both read a stale marker and both poked,
  // doubling the commit rate and the Pages deploys that collide with it.
  // Fix: CLAIM FIRST, dispatch second.
  const guard = new Request("https://kk-reports.internal/__poke-guard");
  if (await caches.default.match(guard)) return;
  // Claim this edge before any further await, so a second request arriving
  // mid-flight sees the guard rather than racing us to the KV read.
  try {
    await caches.default.put(guard, new Response("1", {
      headers: { "Cache-Control": "max-age=300" },
    }));
  } catch (e) { /* cache unavailable — the KV claim below still applies */ }
  ctx.waitUntil((async () => {
    try {
      const raw = await env.REPORTS.get("last_poke");
      const last = raw ? Date.parse(JSON.parse(raw).ts) : 0;
      if (Date.now() - last < 30 * 60 * 1000) return;
      // Stake the KV claim BEFORE the slow POST. dispatchPriceRun overwrites
      // this with the real outcome; what matters is that the window where a
      // racer sees an old timestamp is now a KV write, not a round-trip to
      // GitHub. (KV is eventually consistent, so a cross-edge race inside the
      // propagation window is still possible — it is merely rare now, and a
      // double poke stays harmless: the concurrency group serialises the runs
      // and an unchanged run commits nothing.)
      await env.REPORTS.put("last_poke", JSON.stringify({
        ts: new Date().toISOString(), source: "traffic-deadman",
        status: null, error: "claimed, dispatch in flight",
      }));
      await dispatchPriceRun(env, "traffic-deadman");
    } catch (e) { /* best-effort */ }
  })());
}

// Cron-context refresh: scheduled() subrequests carry no visitor identity, so
// (unlike the request-context pass-through) viada.lt's WAF evaluates Cloudflare
// itself, not a datacenter caller. KV-write economy: HTML written only when it
// actually changed (~a handful/day); one small probe record per cron fire.
async function refreshViadaCache(env) {
  const probe = { ts: new Date().toISOString(), statuses: {} };
  for (const slug of VIADA_SLUGS) {
    try {
      const r = await fetch(VIADA_TARGET(slug), { headers: VIADA_HEADERS, redirect: "follow" });
      probe.statuses[slug] = r.status;
      if (r.status === 200) {
        const html = await r.text();
        const old = await env.REPORTS.get("viada_html:" + slug);
        if (old !== html)
          await env.REPORTS.put("viada_html:" + slug, html, { expirationTtl: 7 * 86400 });
      } else if (r.status === 404) {
        // promo page removed (deal over) — drop the copy so the proxy 404s too
        await env.REPORTS.delete("viada_html:" + slug);
      }
    } catch (e) {
      probe.statuses[slug] = "ERR:" + (e && e.message ? e.message.slice(0, 60) : "?");
    }
  }
  await env.REPORTS.put("viada_probe", JSON.stringify(probe), { expirationTtl: 3 * 86400 });
}

// Only scheduled reads of the two public operator directories. Do not publish
// raw app responses (they also contain unrelated retail and device metadata).
const DIRECTORIES = { bp: ["111703588", 80], viadalt: ["178715423", 120] };

async function refreshDirectory(env, slug) {
  const [brand, floor] = DIRECTORIES[slug];
  const key = "directory:" + slug;
  const old = await env.REPORTS.get(key, "json");
  const now = new Date();
  const retryMs = old?.status === "ok" ? 3 * 3600000 : 25 * 60000;
  if (now.getTime() - Date.parse(old?.checked_utc) < retryMs) return;
  const snapshot = { ...old, checked_utc: now.toISOString(), status: "unavailable" };
  try {
    const r = await fetch("https://mobileapi.fscc.lt/" + slug + "/api/stations?pageSize=500", {
      headers: { "Accept": "application/json", "User-Agent": "Fuelis.lt/1.0 (+https://fuelis.lt/)" },
      // This Worker's compatibility date does not support redirect: "error".
      // r.ok below rejects 3xx without following another host.
      redirect: "manual", signal: AbortSignal.timeout(12000),
    });
    if (!r.ok) {
      snapshot.status = "HTTP " + r.status;
    } else {
      const { data, total } = await r.json();
      snapshot.status = "incomplete";
      if (Array.isArray(data) && data.length === total && total >= floor && total <= 500 &&
          total >= (old?.total || 0) * 0.9 && data.every(s =>
            s?.brand?.code === brand && typeof s.address === "string" && s.address.trim() &&
            typeof s.location?.latitude === "number" && s.location.latitude >= 53.7 && s.location.latitude <= 56.6 &&
            typeof s.location.longitude === "number" && s.location.longitude >= 20.8 && s.location.longitude <= 27 &&
            (!s.city || typeof s.city === "string")) &&
          new Set(data.map(s => s.address.trim())).size === total &&
          new Set(data.map(s => [s.location.latitude, s.location.longitude].join(","))).size === total) {
        snapshot.data = data.map(({ address, city, location }) => ({
          address, city: city || "", brand: { code: brand },
          location: { latitude: location.latitude, longitude: location.longitude },
        }));
        snapshot.total = total;
        snapshot.fetched_utc = snapshot.checked_utc;
        snapshot.status = "ok";
      }
    }
  } catch { /* preserve the previous successful snapshot and its actual date */ }
  await env.REPORTS.put(key, JSON.stringify(snapshot), { expirationTtl: 7 * 86400 });
}

// Live EV occupancy proxy: the Lithuania NAP OCPI endpoint is open but blocks
// browser CORS, so we fetch it here and return a compact {ocpi_id: {a,t,s}} map
// (a=available, t=total charging points, s=overall status). Edge-cached 180s.
const OCPI_LOCATIONS = "https://ev.vialietuva.lt/ocpi/2.3.0/locations";

// The feed's last_updated stamps are NAIVE Europe/Vilnius local time. Build a
// comparable "now" the same way so age math is correct regardless of runtime tz.
function vilniusNowMs() {
  const s = new Date().toLocaleString("sv-SE", { timeZone: "Europe/Vilnius" });
  return Date.parse(s.replace(" ", "T"));
}

// Public Enefit map, 2026-12-17. These charger IDs were read from actual
// site selections. Do not infer IDs from EVSE numbers or an address alone.
// Only query when Via Lietuva has not recorded a change for over 24 hours.
const ENEFIT_IDS = new Map(Object.entries({
  CH10018: 22540, CH10019: 22542, CH10020: 22626, CH10022: 22543, CH10176: 27225,
  CH10179: 32141, CH10404: 32847, CH10405: 32846, CH10420: 44187, CH10421: 44188,
  CH10422: 44189, CH10423: 44190, CH10451: 54142, CH10452: 54172, CH10479: 57323,
  CH10485: 57353, CH10490: 57383, CH10613: 56873, CH10614: 56903, CH10664: 59184,
  CH10665: 59214, CH10676: 60042, CH10677: 60043, CH10679: 60044, CH10867: 60109,
  CH10868: 60110, CH10869: 60107, CH10870: 60108, CH10880: 60071, CH10885: 60148,
  CH10886: 60147, CH10889: 60146, CH10890: 60145,
}));

async function checkEnefit(candidates) {
  if (!candidates.length) return;
  const ids = candidates.flatMap(c => [...c.counts.keys()].map(ref => ENEFIT_IDS.get(ref)));
  if (new Set(ids).size !== ids.length) return;
  const response = await fetch("https://account.enefitvolt.com/stationFacade/findStationsByIds", {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(3500),
    headers: { "Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "Fuelis.lt/1.0 (+https://fuelis.lt/)" },
    body: JSON.stringify({ filterByIds: ids }),
  });
  if (!response.ok) return;
  const { success, data } = await response.json();
  if (success !== true || !Array.isArray(data) || data.length !== ids.length) return;
  const rows = new Map(data.map(r => [r.id, r]));
  if (rows.size !== ids.length || !ids.every(id => rows.has(id))) return;
  const checked = Date.now();
  for (const { status, coords, counts } of candidates) {
    // All active OCPI points at this exact site must be accounted for once.
    const sockets = new Set();
    let free = 0, charging = 0;
    const complete = [...counts].every(([ref, count]) => {
      const row = rows.get(ENEFIT_IDS.get(ref));
      if (row.caption !== ref || row.addressCountryIso3Code !== "LTU" ||
          row.siteStationAccessLevel !== "PUBLIC" || row.isManaged !== true ||
          row.deleted !== false || row.inMaintenance !== false || row.comingSoon !== false ||
          !(Math.abs(row.latitude - Number(coords?.latitude)) < 0.00001 &&
            Math.abs(row.longitude - Number(coords?.longitude)) < 0.00001) ||
          !Array.isArray(row.stationSockets) || row.stationSockets.length !== count) return false;
      return row.stationSockets.every(p => {
        if (!Number.isSafeInteger(p?.id) || sockets.has(p.id) || p.stationId !== row.id ||
            p.deleted !== false || p.inMaintenance !== false || p.stationInMaintenance !== false ||
            p.blocked !== false || p.reserved !== false) return false;
        sockets.add(p.id);
        if (p.socketStatusId === "AVAILABLE" && row.stationStatusId === "AVAILABLE") free++;
        else if (p.socketStatusId === "CHARGING") charging++;
        else if (p.socketStatusId !== "UNKNOWN") return false;
        return true;
      });
    });
    if (!complete || sockets.size !== status.t) continue;
    // Keep the OCPI values and age intact for older clients and diagnostics.
    // checked means a map read, never a new heartbeat from the charger.
    status.enefit = { a: free, s: free ? "available" : charging === status.t ? "busy" : "unknown", checked };
  }
}

async function evStatus() {
  // Via Lietuva groups rows into locations after pagination. A 1000-row
  // request can return 866 locations, but the next offset is still 1000.
  const limit = 1000;
  const sites = new Map();
  async function page(offset) {
    const r = await fetch(`${OCPI_LOCATIONS}?offset=${offset}&limit=${limit}`,
                          { headers: { "Accept": "application/json" } });
    if (!r.ok) throw new Error("OCPI location page unavailable");
    const { status_code, data } = await r.json();
    if (status_code !== 1000 || !Array.isArray(data) || !data.length)
      throw new Error("Invalid OCPI location page");
    return { data, total: Number(r.headers.get("X-Total-Count")),
             step: Math.min(limit, Number(r.headers.get("X-Limit") || limit)) };
  }
  const collect = (batch) => {
    for (const loc of batch) {
      if (loc.id == null) continue;
      const id = String(loc.id);
      if (!sites.has(id)) sites.set(id, { evses: new Map(), ts: 0 });
      const slot = sites.get(id);
      if (loc.party_id === "E85" && loc.country_code === "LT") slot.ene = loc.coordinates;
      for (const e of loc.evses || []) {
        const key = String(e.uid ?? e.evse_id ?? "");
        if (!key) continue;
        const t = Date.parse(e.last_updated || "") || 0;
        const prev = slot.evses.get(key);
        // Pages can overlap or change while we read them. Retain the newest
        // observation, including removals, before calculating occupancy.
        if (!prev || t > prev.t) slot.evses.set(key, { status: e.status, t, ref: e.physical_reference });
        else if (t === prev.t && prev.status !== e.status)
          prev.status = prev.status === "REMOVED" || e.status === "REMOVED" ? "REMOVED" : "UNKNOWN";
      }
      const lt = Date.parse(loc.last_updated || "") || 0;
      if (lt > slot.ts) slot.ts = lt;
    }
  };
  const { data, step, total } = await page(0);
  if (!Number.isSafeInteger(step) || step < 1 || !Number.isSafeInteger(total) || total < data.length)
    throw new Error("Invalid OCPI pagination");
  collect(data);
  const CONC = 10;
  for (let start = step; start < total; start += step * CONC) {
    const requests = [];
    for (let offset = start; offset < total && requests.length < CONC; offset += step)
      requests.push(page(offset));
    for (const batch of await Promise.all(requests)) {
      if (batch.total !== total || batch.step !== step) throw new Error("OCPI pagination changed");
      collect(batch.data);
    }
  }

  const out = {};
  const candidates = [];
  const nowV = vilniusNowMs();
  for (const [id, slot] of sites) {
    const evses = [...slot.evses.values()].filter(e => e.status !== "REMOVED");
    if (!evses.length) continue;               // all points removed — no status to show
    let avail = 0;
    for (const e of evses) {
      if (e.status === "AVAILABLE") avail++;
      if (e.t > slot.ts) slot.ts = e.t;
    }
    let s = "unknown";
    if (avail > 0) s = "available";
    else if (evses.some(e => e.status === "CHARGING" || e.status === "BLOCKED")) s = "busy";
    else if (evses.some(e => e.status === "OUTOFORDER" || e.status === "INOPERATIVE")) s = "down";
    const o = { a: avail, t: evses.length, s };
    // m = minutes since the operator last updated this site (data freshness).
    if (slot.ts) o.m = Math.max(0, Math.round((nowV - slot.ts) / 60000));
    if (slot.ene && o.m > 1440 && evses.every(e => ENEFIT_IDS.has(e.ref))) {
      const counts = new Map();
      for (const e of evses) counts.set(e.ref, (counts.get(e.ref) || 0) + 1);
      candidates.push({ status: o, coords: slot.ene, counts });
    }
    out[id] = o;
  }
  await checkEnefit(candidates).catch(() => {}); // optional, never lose the national feed
  return out;
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { headers: CORS });

    // Traffic-driven dead-man: app visits keep the price pipeline alive even
    // when every cron is dead (never blocks or fails the actual request).
    try { await maybeTrafficPoke(env, ctx); } catch (e) {}

    // Real per-IP rate limit on writes (native Workers binding; guarded so the
    // Worker still runs if the binding is ever absent). 30 write-POSTs / 60s / IP.
    if (req.method === "POST" && env.RL) {
      const ip = req.headers.get("CF-Connecting-IP") || "0";
      try {
        const { success } = await env.RL.limit({ key: ip });
        if (!success) return json({ error: "rate limited" }, 429);
      } catch (e) { /* binding hiccup — fall through to the cache-based guards */ }
    }

    // Datacenter-IP workaround for the Viada promo fetcher: viada.lt sits behind
    // Cloudflare bot protection (enabled ~2026-07-08) that 403s GitHub Actions
    // runners. IMPORTANT (measured 2026-07-15): a Worker subrequest to another
    // Cloudflare-proxied zone KEEPS the original visitor's identity, so a live
    // pass-through fetch here is 403'd for runner callers too. The cron handler
    // has no visitor context, so scheduled() refreshes the pages into KV
    // (viada_html:<slug>) and this route serves live-if-possible, KV otherwise.
    // NOT an open proxy: slug-whitelisted viada.lt promo pages only, GET-only.
    if (url.pathname === "/proxy/viada" && req.method === "GET") {
      const slug = url.searchParams.get("slug") || "";
      // STRICT whitelist (was a character-class regex): bounds the cache-key
      // space, KV reads, and upstream fetches to exactly the six curated pages.
      if (!VIADA_SLUGS.includes(slug))
        return json({ error: "bad slug" }, 400);
      const html = (body, status, srcTag, cacheable) => {
        const r = new Response(body, {
          status, headers: { ...CORS, "Content-Type": "text/html; charset=utf-8",
                             "X-Fuelis-Source": srcTag,
                             "Cache-Control": cacheable ? "public, max-age=600" : "no-store" },
        });
        return r;
      };
      const cacheKey = new Request(url.origin + "/__viada/" + slug);
      const hit = await caches.default.match(cacheKey);
      if (hit) return hit;
      let upstream = null;
      try {
        upstream = await fetch(VIADA_TARGET(slug), { headers: VIADA_HEADERS, redirect: "follow" });
      } catch (e) { /* fall through to KV */ }
      if (upstream && upstream.status === 200) {
        const resp = html(await upstream.text(), 200, "live", true);
        ctx.waitUntil(caches.default.put(cacheKey, resp.clone()));
        return resp;
      }
      const cached = await env.REPORTS.get("viada_html:" + slug);
      if (cached !== null) return html(cached, 200, "kv-cron-cache", false);
      // no live page, no cron copy — pass the real status through (404 must
      // stay 404: an absent promo page means the deal isn't running)
      return html(upstream ? await upstream.text() : "", upstream ? upstream.status : 502,
                  "live-error", false);
    }

    // Cron-fetch health: when did scheduled() last probe viada.lt and what did
    // it get per page? (Diagnoses whether cron-context fetches pass the WAF.)
    if (url.pathname === "/viada-probe" && req.method === "GET") {
      const raw = await env.REPORTS.get("viada_probe");
      return json(raw ? JSON.parse(raw) : { never_ran: true });
    }

    // Scheduler dead-man readout: last cron fire + last GitHub dispatch outcome.
    // One curl answers "is Cloudflare's cron firing?" and "is GH_TOKEN alive?" —
    // the 2026-07-17 incident (both schedulers quiet overnight, site silently
    // a day stale) took manual forensics to even notice.
    if (url.pathname === "/health" && req.method === "GET") {
      const [cron, poke] = await Promise.all([
        env.REPORTS.get("viada_probe"), env.REPORTS.get("last_poke"),
      ]);
      return json({
        now: new Date().toISOString(),
        last_cron_fire: cron ? JSON.parse(cron).ts : null,
        last_dispatch: poke ? JSON.parse(poke) : null,
      });
    }

    if (url.pathname === "/ev-status" && req.method === "GET") {
      const cache = caches.default;
      // Fixed cache key (ignore ?query) — otherwise a ?_=random cache-buster
      // bypasses the edge cache and turns us into an amplifier hammering the
      // upstream OCPI feed on every request.
      const cacheKey = new Request(url.origin + "/ev-status?v=3");
      let hit = await cache.match(cacheKey);
      if (hit) return hit;
      const data = await evStatus().catch(() => null);
      if (!data || !Object.keys(data).length) return json({}, 503);
      const resp = new Response(JSON.stringify(data), {
        headers: { ...CORS, "Content-Type": "application/json", "Cache-Control": "public, max-age=180" },
      });
      ctx.waitUntil(cache.put(cacheKey, resp.clone()));
      return resp;
    }

    // KV-op economy (free tier: 100k reads but only 1k writes/day): GETs of the
    // KV blobs are edge-cached ~30s so page loads cost ~0 KV reads; the POSTs
    // purge the cache (same-colo) so fresh reports still appear immediately.
    const kvCacheKey = (name) => new Request(url.origin + "/__kv/" + name);
    const cachedKv = async (name, maxAge) => {
      const hit = await caches.default.match(kvCacheKey(name));
      if (hit) return hit;
      const raw = await env.REPORTS.get(name);
      const resp = new Response(raw || "{}", {
        headers: { ...CORS, "Content-Type": "application/json", "Cache-Control": "public, max-age=" + maxAge },
      });
      ctx.waitUntil(caches.default.put(kvCacheKey(name), resp.clone()));
      return resp;
    };

    const directory = /^\/directories\/(bp|viadalt)$/.exec(url.pathname);
    if (directory && req.method === "GET") {
      return cachedKv("directory:" + directory[1], 120);
    }

    if (url.pathname === "/reports" && req.method === "GET") {
      return cachedKv(KEY, 30);
    }

    // User reports about EV chargers ("neveikia" / "veikia" counter-report).
    // Latest report per charger wins; whole blob expires after 48h so stale
    // complaints clear themselves once people stop renewing them.
    if (url.pathname === "/ev-reports" && req.method === "GET") {
      return cachedKv("evreports", 30);
    }

    if (url.pathname === "/ev-report" && req.method === "POST") {
      let body;
      try { body = await req.json(); } catch { return json({ error: "bad json" }, 400); }
      const charger = (body && body.charger || "").toString();
      const status = body && body.status;
      const price = (body && body.price != null) ? Number(body.price) : null;
      if (!charger || charger.length > 200) return json({ error: "bad charger" }, 400);
      if (status == null && price == null) return json({ error: "empty report" }, 400);
      if (status != null && !["broken", "ok", "busy"].includes(status)) return json({ error: "bad status" }, 400);
      if (price != null && !(price >= 0.05 && price <= 2)) return json({ error: "price out of range" }, 400);
      const ip = req.headers.get("CF-Connecting-IP") || "0";
      if (await recentlyWrote(ctx, ip, "evrep", 15)) return json({ error: "slow down" }, 429);

      const raw = await env.REPORTS.get("evreports");
      const all = raw ? JSON.parse(raw) : {};
      const cur = all[charger] || {};
      if (status != null) { cur.s = status; cur.ts = Date.now(); }
      if (price != null) { cur.p = Math.round(price * 1000) / 1000; cur.pts = Date.now(); }
      all[charger] = cur;

      // Age out reports older than 72h independently, so a "neveikia" doesn't
      // live forever just because unrelated reports keep renewing the blob TTL.
      const cutoff = Date.now() - 72 * 3600 * 1000;
      for (const kk of Object.keys(all)) {
        const e = all[kk];
        if ((e.ts || 0) < cutoff && (e.pts || 0) < cutoff) delete all[kk];
      }

      const keys = Object.keys(all);
      if (keys.length > 500) {                   // bound the blob size
        const newest = (o) => Math.max(o.ts || 0, o.pts || 0);
        keys.sort((a, b) => newest(all[a]) - newest(all[b]));
        for (const k of keys.slice(0, keys.length - 500)) delete all[k];
      }
      await env.REPORTS.put("evreports", JSON.stringify(all), { expirationTtl: TTL });
      ctx.waitUntil(caches.default.delete(kvCacheKey("evreports")));
      return json({ ok: true });
    }

    // Visitor counter at one endpoint: POST /count (or /hit) logs a visit and
    // returns {total,today}; GET /count reads without incrementing (owner check).
    // KV-op economy: everything lives in ONE key {t,d,day} (1 read + 1 write per
    // counted visit, was 2+2), and GETs are edge-cached 60s (~0 KV reads). KV is
    // eventually consistent → the total is approximate under heavy concurrency,
    // which is exactly right for a "visitors" number.
    if (url.pathname === "/count" || url.pathname === "/hit") {
      const today = vilniusDay();
      const readVisits = async () => {
        const raw = await env.REPORTS.get("visits2");
        if (raw) { try { return JSON.parse(raw); } catch (e) {} }
        // one-time migration from the old two-key layout
        const [tot, day] = await Promise.all([
          env.REPORTS.get(VISITS_TOTAL),
          env.REPORTS.get("visits:" + today),
        ]);
        return { t: parseInt(tot || "0", 10), d: parseInt(day || "0", 10), day: today };
      };
      // Only a real POST increments; GET/HEAD/probe just read (HEAD used to inflate it).
      if (req.method !== "POST") {
        const hit = await caches.default.match(kvCacheKey("count"));
        if (hit) return hit;
        const v = await readVisits();
        const resp = new Response(JSON.stringify({ total: v.t, today: v.day === today ? v.d : 0 }), {
          headers: { ...CORS, "Content-Type": "application/json", "Cache-Control": "public, max-age=60" },
        });
        ctx.waitUntil(caches.default.put(kvCacheKey("count"), resp.clone()));
        return resp;
      }
      // Cap writes to ~one per IP per day: blocks the write-quota drain AND
      // counter inflation, while still counting each real visitor once.
      const ip = req.headers.get("CF-Connecting-IP") || "0";
      const v = await readVisits();
      if (await recentlyWrote(ctx, ip, "count-" + today, 86400)) {
        return json({ total: v.t, today: v.day === today ? v.d : 0 });   // no KV write
      }
      v.t += 1;
      v.d = (v.day === today ? v.d : 0) + 1;
      v.day = today;
      await env.REPORTS.put("visits2", JSON.stringify(v));
      ctx.waitUntil(caches.default.delete(kvCacheKey("count")));
      return json({ total: v.t, today: v.d });
    }

    if (url.pathname === "/report" && req.method === "POST") {
      let body;
      try { body = await req.json(); } catch { return json({ error: "bad json" }, 400); }
      const station = (body && body.station || "").toString();
      const fuel = body && body.fuel;
      const price = Number(body && body.price);
      if (!station || station.length > 200) return json({ error: "bad station" }, 400);
      if (!FUELS.includes(fuel)) return json({ error: "bad fuel" }, 400);
      if (!(price >= 0.3 && price <= 3.5)) return json({ error: "price out of range" }, 400);
      const rip = req.headers.get("CF-Connecting-IP") || "0";
      if (await recentlyWrote(ctx, rip, "report", 15)) return json({ error: "slow down" }, 429);

      const raw = await env.REPORTS.get(KEY);
      const all = raw ? JSON.parse(raw) : {};
      const rec = { price: Math.round(price * 1000) / 1000, ts: Date.now() };
      if (body && body.discount) rec.d = true;   // reporter flagged it as a discounted (loyalty) price
      (all[station] = all[station] || {})[fuel] = rec;

      // Prune oldest stations if we exceed the cap.
      const keys = Object.keys(all);
      if (keys.length > MAX_STATIONS) {
        const newest = (o) => Math.max(...Object.values(o).map((v) => v.ts));
        keys.sort((a, b) => newest(all[a]) - newest(all[b]));
        for (const k of keys.slice(0, keys.length - MAX_STATIONS)) delete all[k];
      }

      await env.REPORTS.put(KEY, JSON.stringify(all), { expirationTtl: TTL });
      ctx.waitUntil(caches.default.delete(kvCacheKey(KEY)));
      return json({ ok: true, station, fuel, price: all[station][fuel].price });
    }

    return json({ error: "not found" }, 404);
  },

  // Cron trigger (see wrangler.toml): GitHub's own scheduler has been dropping
  // most of its slots (2026-07-08/09: hour-plus gaps straight across LEA's 10:00
  // publication), so Cloudflare — whose crons fire reliably — pokes the price
  // workflow via workflow_dispatch instead. The workflow's concurrency group +
  // no-change commit skip make redundant pokes free.
  async scheduled(event, env, ctx) {
    // WEEKDAY GATE LIVES HERE, NOT IN THE CRON EXPRESSION.
    //
    // The cron used to say "* * 1-5" and we assumed Mon-Fri. It is not. Measured
    // across four consecutive days (2026-08-06..09): fired Thu, SILENT Fri,
    // SILENT Sat, fired Sun. Standard cron (0=Sunday) predicts Friday fires —
    // it did not. Cloudflare's numbering makes "1-5" mean SUNDAY..THURSDAY.
    //
    // That single fact explains both incidents previously written off as
    // "Cloudflare cron delivery randomly dies": 2026-07-23 and 2026-08-06 each
    // show the identical signature — last fire THURSDAY 22:00, nothing Friday
    // or Saturday, back on Sunday. The scheduler was never broken and the
    // "revival lever" never revived anything; Friday, a LEA PUBLISH DAY, simply
    // had no Cloudflare cron at all, while Sunday ran ~27 times for nothing.
    //
    // So the cron expressions no longer carry a day field (they fire every day)
    // and the weekday decision is made here, where getUTCDay() is unambiguously
    // 0=Sunday. Correct under either numbering, and it cannot silently drift
    // again. LEA does not publish on weekends.
    const dow = new Date(event.scheduledTime || Date.now()).getUTCDay();
    if (dow === 0 || dow === 6) return;

    // Independent of the dispatch path. Reuse existing morning and midday
    // triggers, including a retry slot if one of the triggers is missed.
    const at = new Date(event.scheduledTime || Date.now());
    if ([4, 5, 11, 12].includes(at.getUTCHours()) && [0, 30].includes(at.getUTCMinutes()))
      ctx.waitUntil(Promise.allSettled(Object.keys(DIRECTORIES).map(slug => refreshDirectory(env, slug))));

    // Refresh the Viada promo-page KV cache BEFORE poking the workflow, so the
    // run that this poke triggers already finds today's pages in /proxy/viada.
    ctx.waitUntil((async () => {
      try { await refreshViadaCache(env); } catch (e) { /* never block the poke */ }
      await dispatchPriceRun(env, "cron");
    })());
  },
};
