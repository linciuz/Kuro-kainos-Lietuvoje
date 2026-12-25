const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const app = fs.readFileSync(path.join(__dirname, '../app.js'), 'utf8');
const functions = ['stationKey', 'loadDiscrepancies', 'flagFor', 'stationPriceTime', 'stationCardHtml'].map(name => {
    const found = app.match(new RegExp('^(?:async )?function ' + name + '\\([^]*?^}', 'm'));
    assert.ok(found, name);
    return found[0];
}).join('\n');
let payload = { lea_date: input.date, items: input.items };
const context = vm.createContext({ DATA: { updated: input.date }, fuelType: 'lpg',
    DISCREP: { items: [], byStation: {} }, fetchTimeout: () => undefined,
    userPos: null, REPORT_API: null, effPrice: s => s[context.fuelType],
    t: (key, args) => key === 'flag_change' ? `Price warning: €${args.price}/L` : key,
    esc: String, escAttr: String, reportFor: () => null, loyaltyCents: () => 0,
    favKey: s => context.stationKey(s), isFav: () => false,
    stationAddressHtml: s => s.address, stationMunicipalityHtml: s => s.municipality,
    fuelChips: () => '', navButtons: () => '',
    fetch: async () => ({ ok: true, json: async () => payload }) });
vm.runInContext(functions, context);
(async () => {
    await context.loadDiscrepancies();
    for (const station of input.stations.filter(s => s.network === 'UAB Saurida')) {
        const item = input.items.find(it => it.station_key === context.stationKey(station));
        assert.equal(Boolean(context.flagFor(station)), Boolean(item));
    }
    payload = { ...payload, lea_date: '2026-08-11' }; // recorded old comparison date
    await context.loadDiscrepancies();
    assert.equal(context.DISCREP.items.length, 0);
    assert.ok(input.stations.every(s => context.flagFor(s) == null));

    // A newer network minimum can accompany an older station snapshot.
    // It is not an updated price for either individual station.
    const first = { network: 'UAB Circle K Lietuva', address: 'Kareivių g. 3',
        municipality: 'Vilniaus m. sav.', petrol95: 1.614 };
    const second = { ...first, address: 'J. Dailidės g. 10',
        municipality: 'Marijampolės sav.', petrol95: 1.619 };
    const chainQuote = { scope: 'network_lowest', networks: [first.network],
        fuel: 'petrol95', live: 1.719 };
    context.DATA.updated = '2026-12-02';
    context.fuelType = 'petrol95';
    payload = { lea_date: '2026-12-02', items: [chainQuote] };
    await context.loadDiscrepancies();
    assert.equal(context.DISCREP.items.length, 1); // General price notice still has its source.
    for (const station of [first, second]) {
        const card = context.stationCardHtml(station);
        assert.ok(card.includes(`class="station-price">€${station.petrol95.toFixed(3)}`));
        assert.doesNotMatch(card, /change-flag|1\.719/);
    }

    // A station-scoped comparison is still shown only for its exact match.
    payload.items = [chainQuote, { ...chainQuote, scope: 'per_station',
        station_key: context.stationKey(first), live: 1.701 }];
    await context.loadDiscrepancies();
    assert.match(context.stationCardHtml(first), /change-flag.*€1\.701\/L/);
    assert.doesNotMatch(context.stationCardHtml(second), /change-flag/);
})().catch(e => { console.error(e); process.exitCode = 1; });
