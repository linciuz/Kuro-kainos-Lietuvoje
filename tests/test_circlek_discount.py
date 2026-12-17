"""Regression for the Circle K copy in the actual Discounts row renderer."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class CircleKDiscountTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for the UI renderer")
    def test_links_current_weekend_terms_without_promising_wednesday_coupon(self):
        subprocess.run(["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync("app.js", "utf8");
const row = app.slice(app.indexOf("function loyaltyRowHtml("), app.indexOf("// Networks that existed"));
const translations = fs.readFileSync("i18n.js", "utf8");
const circle = "UAB Circle K Lietuva";
const neste = "UAB Neste Lietuva";
const viada = "UAB Viada LT";
let day;
const context = vm.createContext({
    Date: class { getDay() { return day; } },
    LOYALTY: {cents: {[circle]: 3.5}, enabled: true},
    LOYALTY_MAX: 25, LOYALTY_TYPICAL: {},
    LOYALTY_NOTES: {[circle]: "loyalty_note_circlek"},
    esc: String, escAttr: String, loyaltyFmt: String,
    loyaltyPreviewHtml: () => "", localTodayISO: () => "2026-12-16",
    VIADA_PROMO: {valid_date: "2026-12-16", prices: {diesel: 1.75}},
    NESTE_PROMO: {valid_date: "2026-12-16", cents: 7},
});
vm.runInContext(translations + "\n" + row, context);
const locales = vm.runInContext("LANGS.map(x => x.code)", context);
assert.equal(locales.length, 11);
for (const locale of locales) {
    vm.runInContext("lang = " + JSON.stringify(locale), context);
    for (day of [3, 5, 6, 0]) {
        const html = context.loyaltyRowHtml("Circle K", circle);
        assert.match(html, /href="https:\/\/www\.circlek\.lt\/10ct"/);
        assert.match(html, /2027-01-06/);
        assert.match(html, /−10/);
        assert.match(html, /value="3\.5"/);
        assert.doesNotMatch(html, /2026-11-04|−12|class="loyalty-row-note wed|loyalty_ck_terms/);
    }
}
day = 3;
assert.match(context.loyaltyRowHtml("Neste", neste), /data-promolock="1"/);
assert.match(context.loyaltyRowHtml("Viada", viada), /€1\.750/);
assert.doesNotMatch(context.loyaltyRowHtml("Viada", viada), /circlek\.lt/);
"""], cwd=ROOT, check=True)
