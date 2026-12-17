# Report-a-price backend (Cloudflare Worker)

A tiny free serverless endpoint that stores user-reported fuel prices so all
app users see them. Free tier (100k reads / 1k writes per day) is far more than
enough.

## Deploy (one time, ~5 min)

```bash
npm i -g wrangler          # or use npx wrangler
cd worker
wrangler login             # opens browser; needs a free Cloudflare account

# 1) create the KV store and copy the printed id into wrangler.toml
wrangler kv namespace create REPORTS

# 2) deploy
wrangler deploy
```

`wrangler deploy` prints your Worker URL, e.g.
`https://kk-reports.<your-subdomain>.workers.dev`.

## Wire it into the app

Put that URL in `app.js`:

```js
const REPORT_API = "https://kk-reports.<your-subdomain>.workers.dev";
```

Commit & push — GitHub Pages redeploys and the "Pranešti kainą" (report price)
button activates. If `REPORT_API` is left empty, the button is hidden and the
app works exactly as before.

## API

- `GET  /reports` → `{ "network|address|municipality": { "petrol95": {price, ts}, ... } }`
- `POST /report`  `{ station, fuel, price }` → stores it (validates fuel + 0.3–3.5 €/L range)
- `GET  /ev-status` → EV occupancy `{ "<ocpi_id>": {a, t, s, m} }` (a=available,
  t=distinct non-removed charging points, s=available|busy|down|unknown,
  m=minutes since the latest valid location or active EVSE timestamp when known).
  Point states can change while the reported timestamps stay fixed. For example,
  at Dembavos g. 32 (#2621) on 17 December 2026 the national count fell from
  two free to one while all three timestamps still showed 15 December.
  Read the count on each refresh. Keep the age warning independent of that count.
  Via Lietuva groups locations after
  pagination. Advance by the requested page size or a smaller server limit.
  Complete snapshots are cached for 180s. Failed downloads return HTTP 503
  without caching a partial response. If the national record is over 24 hours
  old, a matched public Enefit site can also have `enefit: {a, s, checked}`.
  The timestamp is the map read time in Unix milliseconds. The original
  national fields stay intact. The optional lookup uses one read-only batch
  for known charger IDs from [Enefit's map](https://account.enefitvolt.com/findCharger).
  The December 17, 2026 review matched 336 chargers with 688 sockets at
  164 public sites. One private site and an operator-only location without
  a national ID are excluded. Only extend the ID table after matching every
  active physical reference, position and socket count. An unsuccessful
  check leaves the stale warning. Both location and EVSE timestamps more
  than five minutes in the future are ignored for age calculations.
- `POST /hit`   → increments the visitor counter, returns `{ total, today }`. The
  app calls this at most once per device per day.
- `GET  /count` → reads `{ total, today }` WITHOUT incrementing (owner check:
  just open `https://<your-worker>/count` in a browser).

The visitor number shows in the app footer once `REPORT_API` is set. To keep it
counting but hidden from users, set `SHOW_VISIT_COUNTER = false` in `app.js`
(you can still read it any time at `/count`). The counter shares the `REPORTS`
KV namespace — no extra setup.

Reports are advisory: the app shows a reported price with a caveat and lets the
next official LEA update supersede it. Stored values expire after 72h (so weekend reports survive until Monday's list). Once the
Worker URL is in `REPORT_API`, the EV tab also shows 🟢/🔴 live availability.
