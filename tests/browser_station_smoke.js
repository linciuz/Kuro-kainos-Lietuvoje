// Local preview with real committed data. Abort external requests, including
// the production Worker, visitor counter, maps and analytics.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..');
const snapshot = JSON.parse(fs.readFileSync(path.join(root, 'data/stations.json')));
let feedFailure = null;
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
    '.json': 'application/json', '.png': 'image/png', '.svg': 'image/svg+xml' };
const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url, 'http://localhost').pathname);
    if (pathname === '/data/stations.json' && feedFailure) {
        if (feedFailure === 'disconnect') return req.socket.destroy();
        if (feedFailure === 'truncated') return res.writeHead(200).end('{"stations":');
        return res.writeHead(503).end();
    }
    const file = path.resolve(root, '.' + (pathname === '/' ? '/index.html' : pathname));
    if (!file.startsWith(root + path.sep)) { res.writeHead(403).end(); return; }
    fs.readFile(file, (error, data) => {
        if (error) { res.writeHead(404).end(); return; }
        res.setHeader('Content-Type', types[path.extname(file)] || 'application/octet-stream');
        res.end(data);
    });
});

async function checkOffline(browser, origin, localOnly) {
    const context = await browser.newContext({ locale: 'lt-LT' });
    await context.route('**/*', localOnly);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const state = () => page.evaluate(() => ({
        date: DATA.updated, count: DATA.stations.length, saved: OFFLINE_DATA,
        notice: document.querySelector('#updated-line').textContent === t('offline_note', { date: DATA.updated })
    }));
    await page.goto(origin + '/');
    await page.waitForFunction(async () => navigator.serviceWorker.controller &&
        !!(await caches.match('data/stations.json')) && DATA.stations.length);
    const live = await state();
    assert.equal(live.date, snapshot.updated);
    assert.ok(live.count > 600 && !live.saved && !live.notice);
    // A single visit must save all raw station identities, including aliases.
    const saved = await page.evaluate(async () => (await caches.match('data/stations.json')).json());
    assert.deepEqual(saved, snapshot);
    await context.setOffline(true);
    await page.goto(origin + '/?fuel=diesel');
    await page.waitForFunction(() => DATA.stations.length);
    const offline = { ...live, saved: true, notice: true };
    assert.deepEqual(await state(), offline);
    await context.setOffline(false);
    await page.evaluate(() => load());
    assert.deepEqual(await state(), live);
    // Connected browser, unreachable feed. Old prices must not count as a
    // new observation or overwrite the saved copy, even on a broken HTTP 200.
    await page.evaluate(() => { checkPriceAlerts = () => { throw new Error('alert on stale prices'); }; });
    for (const failure of ['disconnect', '503', 'truncated']) {
        feedFailure = failure;
        await page.evaluate(() => load());
        assert.deepEqual(await state(), offline);
    }
    await page.reload();
    await page.waitForFunction(() => DATA.stations.length);
    assert.deepEqual(await state(), offline);
    feedFailure = null;
    await page.evaluate(() => load());
    assert.deepEqual(await state(), live);
    assert.deepEqual(errors, []);
    await context.close();
    console.log('First visit, offline reload, connection failure, 503, truncated data and recovery passed.');
}

(async () => {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const origin = `http://127.0.0.1:${server.address().port}`;
    const browser = await chromium.launch({ headless: true,
        ...(process.platform === 'win32' ? { channel: 'chrome' } : {}) });
    try {
        const context = await browser.newContext({ serviceWorkers: 'block' });
        let blocked = 0;
        const localOnly = route => {
            if (route.request().method() === 'GET' && route.request().url().startsWith(origin + '/')) return route.continue();
            blocked++; return route.abort();
        };
        await context.route('**/*', localOnly);
        const cold = await context.newPage();
        await cold.route('**/data/stations.json*', route => route.abort());
        await cold.goto(origin + '/', { waitUntil: 'domcontentloaded' });
        await cold.waitForFunction(() => DATA && DATA.stations.length === 0 && OFFLINE_DATA);
        assert.equal(await cold.locator('#stations-list .station-card').count(), 0);
        assert.equal(await cold.evaluate(() => Object.keys(DATA.summary).length), 0);
        await cold.close();
        console.log('Cold offline boot: no invented summary or stations.');
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.goto(origin + '/?muni=' + encodeURIComponent('Panevėžio m. sav.'), { waitUntil: 'domcontentloaded' });
        await page.locator('#stations-list .station-card').first().waitFor();
        await page.locator('#muni-select').selectOption('Panevėžio m. sav.');
        await page.locator('#search').fill('Ramygalos g. 186A');
        const target = page.locator('#stations-list .station-card')
            .filter({ hasText: 'Emsi' }).filter({ hasText: 'Ramygalos g. 186A' });
        await target.waitFor();
        assert.equal(await target.count(), 1);
        const card = await target.innerText();
        const emsi = snapshot.stations.find(s => s.network.includes('Emsi') && s.address.includes('Ramygalos g. 186A'));
        if (emsi.petrol95 != null) assert.ok(card.includes(emsi.petrol95.toFixed(3)), card);
        else assert.equal(await target.locator('.no-price-badge').count(), 1);
        assert.ok(card.includes('Panevėžio m. sav.'), card);
        assert.equal(await target.locator('[title="LEA: Panevėžio r. sav."]').count(), 1);
        const key = await target.locator('.share-btn').getAttribute('data-key');
        assert.ok(key.endsWith('|Panevėžio r. sav.'), key);
        await page.locator('#view-map').click();
        await page.locator('.leaflet-marker-icon').first().waitFor();
        await page.locator('#view-list').click();
        await page.locator('#search').fill('');
        await page.locator('#muni-select').selectOption('');
        await page.waitForFunction(() => document.querySelector('#show-more'));
        const expected = await page.evaluate(() => getRows().length);
        while (await page.locator('#show-more').count()) await page.locator('#show-more').click();
        assert.equal(await page.locator('#stations-list .station-card').count(), expected);
        assert.ok(expected > 600, expected);
        const lea = JSON.parse(fs.readFileSync(path.join(root, 'data/sources/lea_portal.json')));
        const sourceKeys = new Set(lea.stations.map(s => [s.company, s.address, s.municipality].join('|')));
        const priceless = snapshot.stations.filter(s => s.no_price && sourceKeys.has([s.network, s.address, s.municipality].join('|')));
        for (const station of priceless) {
            await page.locator('#btn-' + station.fuels[0]).click();
            await page.locator('#search').fill(station.address);
            const match = page.locator('#stations-list .station-card')
                .filter({ hasText: station.display_address || station.address }).first();
            await match.waitFor();
            assert.equal(await match.locator('.no-price-badge').count(), 1, station.address);
        }
        await page.setViewportSize({ width: 390, height: 844 });
        await page.locator('#btn-petrol95').click();
        await page.locator('#search').fill('Ramygalos g. 186A');
        await page.locator('#muni-select').selectOption('Panevėžio m. sav.');
        await target.waitFor();
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        fs.mkdirSync(path.join(root, '.claude'), { recursive: true });
        await page.screenshot({ path: path.join(root, '.claude/browser-emsi.png'), fullPage: true });
        assert.deepEqual(errors, []);
        console.log(JSON.stringify({ nationalCards: expected, pricelessCards: priceless.length,
            emsiCity: true, rawIdentityPreserved: true, mobileLayout: true, externalRequestsAborted: blocked }));
        await context.close();
        await checkOffline(browser, origin, localOnly);
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => server.close());
