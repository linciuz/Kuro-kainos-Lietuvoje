"""Reproduce the 18 December duplicate alerts across both price workflows."""
import datetime as dt
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_freshness as freshness
import verify_sources as gate
import should_commit


ORLEN = ("[orlen] fetched=2026-12-17 but 2026-12-18 data must exist by now - "
         "scraper failing silently (site change/block?).")
FIRST = dt.datetime.fromisoformat("2026-12-18T12:01:22.219660+02:00")
OIL = "[oil] updated=2026-12-17 but 2026-12-18 expected - oil fetch failing silently."


class DailyAlerts(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "_alarm_state.json"
        self.verdict = root / "_gate_verdict.json"
        self.gap = root / "_lea_gap.json"
        self.enterContext(patch.multiple(gate, ALARM_STATE=self.state, GATE_VERDICT=self.verdict,
                                         GAP_MARKER=self.gap, WARNINGS=[], FAILURES=[]))
        self.enterContext(patch.object(freshness, "GAP_MARKER", self.gap))

    def run_gate(self, now, *messages):
        with patch.object(gate, "run_all_checks"), patch.object(gate, "FAILURES", list(messages)):
            self.assertEqual(gate.evaluate(now), 0)
        return gate.replay()

    def test_quarter_hour_runs_and_13h_cutoff(self):
        self.assertEqual(self.run_gate(FIRST, ORLEN), 1)
        state = self.state.read_bytes()
        self.assertTrue(should_commit.meaningful(b"{}", state, self.state.name))
        for minutes in (1, 15, 20, 30, 60, 75, 120):
            self.assertEqual(self.run_gate(FIRST + dt.timedelta(minutes=minutes), ORLEN), 0)
            self.assertEqual(self.state.read_bytes(), state)
            self.assertIn(ORLEN, gate.load(self.verdict)["warnings"][0])

    def test_migrate_pre_noon_business_date_without_alerting_again(self):
        old = ("[orlen] fetched=N-N-N but N-N-N data must exist by now - scraper failing "
               "silently (site change/block?).|2026-12-17|behind0")
        self.state.write_text(json.dumps({old: FIRST.isoformat()}))
        self.assertEqual(self.run_gate(FIRST.replace(hour=13), ORLEN), 0)
        self.assertEqual(list(gate.load(self.state).values()), [FIRST.isoformat()])

    def test_recovery_does_not_reset_limit_or_hide_different_failure(self):
        self.assertEqual(self.run_gate(FIRST, ORLEN), 1)
        self.assertEqual(self.run_gate(FIRST.replace(minute=16)), 0)
        self.assertEqual(self.run_gate(FIRST.replace(minute=31), ORLEN, OIL), 1)
        self.assertEqual(gate.load(self.verdict)["errors"], [OIL])
        other = "[orlen] prices.diesel missing/implausible: None"
        self.assertEqual(self.run_gate(FIRST.replace(minute=46), ORLEN, OIL, other), 1)
        self.assertEqual(gate.load(self.verdict)["errors"], [other])
        self.assertEqual(self.run_gate(FIRST.replace(hour=15), OIL, ORLEN, other), 0)

    def test_same_price_field_stays_one_failure_as_bad_values_change(self):
        prefix = "[orlen] prices.diesel missing/implausible: "
        self.assertEqual(self.run_gate(FIRST, prefix + "None"), 1)
        self.assertEqual(self.run_gate(FIRST, prefix + "0.0"), 0)
        self.assertEqual(self.run_gate(FIRST, prefix.replace("diesel", "petrol95") + "0"), 1)

    def test_friday_weekend_and_lithuanian_holidays(self):
        # Christmas Eve through Boxing Day 2026, followed by Sunday.
        for day, expected in [(18, 1), (19, 0), (20, 0), (21, 1), (23, 1),
                              (24, 0), (25, 0), (26, 0), (27, 0), (28, 1)]:
            msg = f"[neste] neste_promo.json generated {100 + day}h ago (>96h)"
            self.assertEqual(self.run_gate(FIRST.replace(day=day), msg), expected)
            self.assertEqual(len(gate.load(self.state)), 1)

    def test_overlapping_runs_preserve_other_alerts_and_only_first_fails(self):
        self.assertEqual(self.run_gate(FIRST, ORLEN), 1)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(gate, "ALARM_STATE", Path(tmp) / "winner.json"):
                gate.record_verdict(FIRST + dt.timedelta(seconds=5), [ORLEN, OIL], [], {})
                winner = gate.ALARM_STATE.read_bytes()
        with patch.object(gate.subprocess, "check_output", return_value=winner), \
                patch.object(gate, "now_vilnius", return_value=FIRST + dt.timedelta(seconds=10)):
            self.assertEqual(gate.reconcile(), 0)
            self.assertEqual(gate.replay(), 0)
            self.assertEqual(self.state.read_bytes(), winner)

    def test_push_retry_cannot_erase_the_next_business_day(self):
        self.assertEqual(self.run_gate(FIRST, ORLEN), 1)
        monday = FIRST.replace(day=21)
        other = {gate._fingerprint(OIL): monday.isoformat()}
        with patch.object(gate.subprocess, "check_output", return_value=json.dumps(other)), \
                patch.object(gate, "now_vilnius", return_value=monday):
            gate.reconcile()
            self.assertEqual(gate.load(self.state), other)
            self.assertEqual(gate.replay(), 1)

    def test_missing_or_corrupt_state_cannot_hide_a_failure(self):
        for raw in ("{", "[]", json.dumps({gate._fingerprint(ORLEN): "invalid"})):
            self.state.write_text(raw)
            self.assertEqual(self.run_gate(FIRST, ORLEN), 1)

    def test_lea_grace_and_deadline_share_one_alert(self):
        self.gap.write_text(json.dumps({"lea": "2026-12-18", "ours": "2026-12-17",
                                        "first_seen_utc": FIRST.astimezone(dt.timezone.utc).isoformat()}))
        data = gate.load("data/stations.json")
        data["updated"] = "2026-12-17"
        def check(now):
            gate.FAILURES.clear()
            with patch.object(gate, "load", side_effect=lambda path: data if path == "data/stations.json"
                              else json.loads(Path(path).read_text(encoding="utf-8"))):
                gate.check_stations(now)
            return self.run_gate(now, *[m for m in gate.FAILURES if "official prices" in m])

        self.assertEqual(check(FIRST + dt.timedelta(minutes=45)), 0)
        self.assertEqual(check(FIRST + dt.timedelta(minutes=46)), 1)
        with patch.object(freshness, "lea_newest_price_date", return_value="2026-12-18"), \
                patch.object(freshness, "our_date", return_value="2026-12-17"), \
                patch.object(freshness, "_gap_age_minutes", return_value=47):
            self.assertEqual(freshness.check_only(), 0)
        self.assertEqual(check(FIRST.replace(hour=13)), 0)
        data["updated"] = "2026-12-18"
        self.assertEqual(check(FIRST.replace(hour=14)), 0)
        self.assertFalse(gate.load(self.verdict)["warnings"])
