"""Server-level tests: which copy sends which commands, manual overrides, settings saves.

Runs in demo mode (no EcoFlow calls) against a scratch database; set_force_charge / set_dpu
are wrapped so each test sees exactly which commands would reach the panel.
"""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
import server  # noqa: E402
from db import DB  # noqa: E402
from test_planner import SDGE  # noqa: E402

TZ = server.TZ


def at(h, m=0, day=6):
    return datetime(2026, 11, day, h, m, tzinfo=TZ)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        server.DEMO, server.api, server.LEADER_URL, server.INSTANCE = True, None, "", "me"
        server.CONFIG_FILE, server.db, server.demo = tmp / "config.json", DB(tmp / "t.db"), None
        server.PLAN_FILE = tmp / "rate_plan.json"              # never write a plan into the real data dir
        self.addCleanup(setattr, server, "TZ", server.TZ)
        self.addCleanup(setattr, server.planner, "PLAN", server.planner.PLAN)
        self.addCleanup(server.db.conn.close)
        server.cfg.clear()
        server.cfg.update(server.DEFAULTS, mode="auto", hold_mode="auto", margin_min=900)  # big margin: charge window open all morning
        for k in ("leader", "holder", "lastWould", "lastBal", "onBattery", "lastHold", "unplannedCharge", "solarReset", "forceSwitch", "offAt", "windSet", "windSkip", "modeSet", "dpuSet", "touCharged", "windBack"):
            server.state.pop(k, None)
        server.state["status"] = None
        server.state["log"].clear()                            # log lines from one test mustn't count in the next
        p1 = mock.patch.object(server, "set_force_charge", wraps=server.set_force_charge)
        p2 = mock.patch.object(server, "set_dpu", wraps=server.set_dpu)
        p3 = mock.patch.object(server, "set_reserve", wraps=server.set_reserve)
        p4 = mock.patch.object(server, "set_panel_mode", wraps=server.set_panel_mode)
        self.force, self.dpu2, self.reserve, self.mode = p1.start(), p2.start(), p3.start(), p4.start()
        self.addCleanup(mock.patch.stopall)

    def sent(self):
        return [c.args[1] for c in self.force.call_args_list]

    def panel(self):
        return [b["forceCharge"] for b in server.demo["batteries"]]


class Profiles(unittest.TestCase):
    def test_solar_profile_matches_the_connected_dpus(self):
        p1, p2 = {9: 1.0, 10: 2.0}, {10: 0.5}
        self.assertEqual(server.combined_profile({1: {}, 2: {}}, p1, p2), {10: 2.5})   # two DPUs: hours both learned
        self.assertEqual(server.combined_profile({1: {}}, p1, {}), p1)                # one DPU: its own profile
        self.assertEqual(server.combined_profile({2: {}}, {}, p2), p2)                # one DPU in slot 2
        self.assertEqual(server.combined_profile({1: {}, 2: {}, 3: {}}, p1, p2), {})  # DPU 3 not recorded: combined fit
        self.assertEqual(server.combined_profile({}, p1, p2), {})


class CustomRatePlan(Base):
    PLAN = {"name": "Test evening peak", "timezone": "America/Los_Angeles", "summer_months": [],
            "hours": {"on-peak": [[16, 21]]}, "prices": {"winter": {"off-peak": 0.10, "on-peak": 0.40}}}

    def setUp(self):
        super().setUp()
        old = server.planner.PLAN
        self.addCleanup(setattr, server.planner, "PLAN", old)
        path = Path(tempfile.mkdtemp()) / "rates.json"
        path.write_text(json.dumps(self.PLAN))
        server.planner.use_plan(path)                          # what RATE_PLAN does at startup

    def test_poll_follows_the_plan(self):
        server.tick(at(22))                                    # 10 PM: cheap under this plan (EV2-A: part-peak)
        d = server.state["decision"]
        self.assertEqual(d["effective"]["plan"], "Test evening peak")
        self.assertEqual((d["effective"]["offpeak_start"], d["effective"]["offpeak_end"]), ("21:00", "16:00"))
        self.assertEqual((d["period"], d["price"]), ("off-peak", 0.10))
        self.assertNotEqual(d["kind"], "outside")
        server.tick(at(17))
        self.assertEqual(server.state["decision"]["kind"], "outside")

    def test_bad_plan_file_stops_with_the_reason(self):
        path = Path(tempfile.mkdtemp()) / "rates.json"
        path.write_text(json.dumps({**self.PLAN, "timezone": "Pacific"}))
        with self.assertRaisesRegex(ValueError, "timezone"):
            server.planner.use_plan(path)


class Commands(Base):
    def test_auto_and_in_control_charges(self):
        server.tick(at(6))
        self.assertEqual(self.sent(), [True])
        self.assertEqual(self.panel(), ["FORCE_CHARGE_ON"] * 2)

    def test_target_lowered_to_evening_need(self):
        with mock.patch.object(server, "load_profile", return_value={h: 100 for h in range(24)}):
            server.tick(at(6))
        d = server.state["decision"]
        self.assertIn("evening's need", d["effective"]["target_why"])
        self.assertLess(d["effective"]["min_soc"], 60)

    def test_frozen_panel_data_pauses_automation(self):
        server.fetch()[0]["reportedAt"] = at(5, 35).timestamp()  # last upload 25 min before this tick
        with self.assertRaisesRegex(RuntimeError, "frozen.*5:35 AM.*25 min ago"):
            server.tick(at(6))
        self.assertEqual(self.sent(), [])                          # nothing sent on stale data
        self.assertEqual(server.db.readings_since(0), [])          # and nothing recorded
        server.fetch()[0]["reportedAt"] = at(5, 45).timestamp()  # 15 min ago: the panel's normal cadence since 2026-11-13
        server.tick(at(6))
        self.assertEqual(self.sent(), [True])

    def test_dry_run_never_sends(self):
        server.cfg["mode"] = "dry-run"
        server.tick(at(6))
        self.assertEqual(self.sent(), [])
        self.assertTrue(any("[dry-run] would turn force charge ON" in l for l in server.state["log"]))

    def test_standby_never_sends(self):
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)
        server.tick(at(6))
        self.assertEqual(self.sent(), [])
        self.assertFalse(server.state["control"]["leader"])

    def test_manual_buttons_dont_take_control_away(self):
        server.tick(at(6))                                      # the plan grid-charges
        server.manual_force(False, now=at(6, 5))                # you press Force charge off
        self.assertEqual(self.sent(), [True, False])
        server.tick(at(6, 6))                                   # the plan still wants it: back on
        self.assertEqual(self.sent(), [True, False, True])
        self.assertNotEqual(server.state["decision"]["kind"], "manual")

    def test_own_charge_stopped_after_window_even_on_standby(self):
        server.tick(at(6))                                      # we start a charge
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)
        server.tick(at(15, 1))                                  # standby now, window over
        self.assertEqual(self.sent(), [True, False])
        self.assertFalse(server.cfg["charging_by_us"])

    def test_logs_when_the_battery_takes_over_the_house(self):
        server.cfg["mode"] = "dry-run"
        s = server.fetch()[0]
        s.update(loadWatt=900, gridWatt=900, soc=34)            # house on grid
        server.tick(at(10))                                      # first reading after a start: nothing logged
        server.tick(at(10, 1))
        taken = lambda: [l for l in server.state["log"] if "took over" in l or "back on grid" in l]
        self.assertEqual(taken(), [])
        s.update(gridWatt=60)                                    # battery now supplies 840 W
        server.tick(at(10, 2))
        self.assertEqual(len(taken()), 1); self.assertIn("Battery took over the house", taken()[0]); self.assertIn("34%", taken()[0])
        s.update(gridWatt=800)                                   # 100 W from battery: in the gap, no change
        server.tick(at(10, 3))
        self.assertEqual(len(taken()), 1)
        s.update(gridWatt=900, soc=20)                           # all from grid again
        server.tick(at(21))
        self.assertEqual(len(taken()), 2); self.assertIn("House back on grid", taken()[0])

    def warned(self):
        return [l for l in server.state["log"] if "without our force charge" in l or "Unplanned grid charge ended" in l]

    def test_warns_when_the_panel_grid_charges_on_its_own(self):
        server.cfg["mode"] = "dry-run"                           # we never turn force charge on
        s = server.fetch()[0]
        s.update(loadWatt=700, solarWatt=1500, gridWatt=0, soc=52, solarReserveSoc=95)
        server.tick(at(13))
        self.assertEqual(self.warned(), [])                           # solar covers the house, no grid
        s.update(gridWatt=4700)                                  # 4 kW from grid beyond the 700 W house
        server.tick(at(13, 9)); server.tick(at(13, 10))
        self.assertEqual(len(self.warned()), 1); self.assertIn("4000 W", self.warned()[0]); self.assertIn("solar reserve 95%", self.warned()[0])
        s.update(gridWatt=1000)                                  # tapering (300 W beyond the house): no new line
        server.tick(at(14))
        self.assertEqual(len(self.warned()), 1)
        s.update(gridWatt=0, soc=96)
        server.tick(at(14, 18))
        self.assertEqual(len(self.warned()), 2); self.assertIn("started 1:09 PM", self.warned()[0])
        server.cfg["charging_by_us"] = True                      # our own charge: never a warning
        s.update(gridWatt=4000)
        server.tick(at(14, 20))
        self.assertEqual(len(self.warned()), 2)

    def test_names_storm_guard_when_the_reserves_dont_explain_the_charge(self):
        server.cfg["mode"] = "dry-run"
        s = server.fetch()[0]
        s.update(loadWatt=700, solarWatt=0, gridWatt=4800, soc=93, backupReserveSoc=50, solarReserveSoc=60,
                 stormGuard=True, maxChargeSoc=95)              # 2026-11-18
        server.tick(at(10, 45))
        self.assertIn("Storm Guard is on", self.warned()[0])
        s.update(gridWatt=700, soc=97)
        server.tick(at(11, 4))
        self.assertIn("battery 97%, above the 95% max charge level", self.warned()[0])
        server.state["log"].clear()
        s.update(gridWatt=4800, soc=93, stormGuard=False)        # Storm Guard off: the old hint
        server.tick(at(12))
        self.assertIn("Check the panel's reserve", self.warned()[0])

    def reserves(self):
        return [c.args[1] for c in self.reserve.call_args_list]

    def modes(self):
        return [c.args[0] for c in self.mode.call_args_list]

    def test_holds_battery_off_peak_then_releases_at_3pm(self):
        server.tick(at(6))
        self.assertEqual(self.modes(), [server.TOU])            # held: the panel's TOU mode keeps the house on grid
        self.assertEqual(server.demo["smartBackupMode"], server.TOU)
        server.tick(at(6, 1))
        self.assertEqual(self.modes(), [server.TOU])            # the panel took it: nothing more to send
        server.tick(at(15, 1))
        self.assertEqual(self.modes(), [server.TOU, server.SELF_POWERED])  # part-peak: the battery runs the house
        self.assertEqual(self.reserves(), [])                   # the backup reserve is left alone

    def test_resends_a_mode_the_panel_has_not_taken(self):
        server.tick(at(6))
        server.demo["smartBackupMode"] = server.SELF_POWERED    # the panel hasn't taken (or reported) TOU yet
        server.tick(at(6, 4))
        self.assertEqual(self.modes(), [server.TOU])            # too soon: it may still report it
        server.tick(at(6, 5))
        self.assertEqual(self.modes(), [server.TOU, server.TOU])
        self.assertTrue(any("Panel still in Self-powered mode: sent TOU again" in l for l in server.state["log"]))

    def test_outage_and_handover_release_the_battery(self):
        server.tick(at(6))
        server.demo["gridOnline"] = 0
        server.tick(at(6, 1))
        self.assertEqual(self.modes()[-1], server.SELF_POWERED)
        server.demo["gridOnline"] = 1
        server.tick(at(6, 2))                                   # held again
        self.assertEqual(self.modes()[-1], server.TOU)
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)
        server.tick(at(6, 3))                                   # another copy in control: it sends, this one doesn't
        self.assertEqual(len(self.modes()), 3)

    def test_sets_back_a_hold_left_by_the_reserve(self):
        server.cfg["reserve_held"] = 64                         # held by an older version through the backup reserve
        server.tick(at(6))
        self.assertEqual(self.reserves(), [20])
        self.assertIsNone(server.cfg["reserve_held"])

    def test_releases_when_holding_would_waste_solar(self):
        server.cfg.update(pv_kw=40.0, pv_pr=1.0, lat=1.0)       # a huge array: holding would overflow
        sunny = {"hourly": [(at(h), 900, 0) for h in range(7, 18)], "sunrise": "06:38", "sunset": "17:04"}
        server.fetch()[0]["smartBackupMode"] = server.TOU      # the panel holding the battery by itself
        with mock.patch.object(server, "get_weather", return_value=sunny):
            server.tick(at(8))
        self.assertEqual(self.modes(), [server.SELF_POWERED])  # never held: Self-powered makes room
        self.assertIn("solar", server.state["decision"]["battery"]["why"])

    def test_second_off_peak_block_releases_when_holding_would_waste_solar(self):
        server.planner.PLAN = server.planner.load_plan(SDGE)
        server.cfg.update(pv_kw=40.0, pv_pr=1.0, lat=1.0)       # a huge array: holding 10 AM-2 PM would overflow
        sunny = {"hourly": [(at(h, day=4), 900, 0) for h in range(7, 18)], "sunrise": "06:38", "sunset": "17:04"}
        server.fetch()[0]["smartBackupMode"] = server.TOU      # the panel holding the battery by itself
        with mock.patch.object(server, "get_weather", return_value=sunny):
            server.tick(at(11, day=4))                          # Wednesday 11 AM: off-peak, but past the 6 AM deadline
        self.assertEqual(server.state["decision"]["period"], "off-peak")
        self.assertEqual(self.modes(), [server.SELF_POWERED])  # never held: Self-powered makes room
        self.assertIn("solar", server.state["decision"]["battery"]["why"])

    def test_releases_when_one_dpu_would_overflow_though_the_pair_has_room(self):  # 2026-12-07
        # Each DPU charges only from its own panels: DPU 1 at 90% has 0.9 kWh of room for 1.9 kWh of its sun,
        # while DPU 2's empty 1.1 kWh gets 0.2 kWh. Pooled, 88% of 30.7 kWh has room for all 2.1 kWh: no waste.
        server.cfg.update(capacity_wh=30720, lat=1.0)
        s = server.fetch()[0]
        s.update(soc=88, maxChargeSoc=95, smartBackupMode=server.TOU)
        for b, soc, cap in zip(s["batteries"], (90, 86), (18432, 12288)):
            b.update(soc=soc, fullCapWh=cap)
        sunny = {"hourly": [(at(14), 450, 0), (at(15), 325, 0)], "sunrise": "06:38", "sunset": "17:04"}
        with mock.patch.object(server, "get_weather", return_value=sunny), \
                mock.patch.object(server, "dpu_profiles", return_value=({13: 2.5, 14: 2.5}, {13: 0.25, 14: 0.25})):
            server.tick(at(13))
        self.assertEqual(self.modes(), [server.SELF_POWERED])
        self.assertIn("waste ~1.02 kWh", server.state["decision"]["battery"]["why"])

    def test_dashboard_shows_the_per_dpu_level_of_a_hold(self):
        # DPU 1: 500 Wh of room for 400 Wh of its sun -> 94%; DPU 2 50% -> 51%. Held: nothing overflows.
        server.cfg.update(capacity_wh=20000, lat=1.0)
        s = server.fetch()[0]
        s.update(soc=70, maxChargeSoc=95, smartBackupMode=server.TOU)
        for b, soc in zip(s["batteries"], (90, 50)):
            b.update(soc=soc, fullCapWh=10000)
        sun = {"hourly": [(at(14), 1000, 0), (at(15), 0, 0)], "sunrise": "06:38", "sunset": "17:04"}
        with mock.patch.object(server, "get_weather", return_value=sun), \
                mock.patch.object(server, "dpu_profiles", return_value=({13: 0.4, 14: 0.4}, {13: 0.1, 14: 0.1})):
            server.tick(at(13))
            d = server.state["decision"]
            self.assertTrue(d["battery"]["hold"])
            self.assertEqual((d["wastedKwh"], d["projectedSoc"]), (0.0, 72.5))  # (94% + 51%) / 2
            s["batteries"][1]["enabled"] = 0                   # DPU 2 paused: the panel's level counts DPU 1 only
            server.tick(at(13, 1))
        self.assertAlmostEqual(server.state["decision"]["projectedSoc"], 94, delta=0.1)  # a minute less sun

    def afternoon_sun_at_1am(self, soc, mode=server.TOU):
        # 10 kWh of sun from 3 to 5 PM only, after the deadline; the house takes ~1 kWh of it. Nothing overflows by 3 PM.
        server.cfg.update(capacity_wh=20000, pv_kw=5.0, pv_pr=1.0, lat=1.0)
        server.fetch()[0].update(soc=soc, maxChargeSoc=95, loadWatt=500, smartBackupMode=mode)
        sun = {"hourly": [(at(16), 1000, 0), (at(17), 1000, 0)], "sunrise": "06:38", "sunset": "17:04"}
        with mock.patch.object(server, "get_weather", return_value=sun):
            server.tick(at(1))
        return server.state["decision"]["battery"]

    def test_releases_off_peak_when_the_afternoon_sun_would_overflow(self):  # 2026-12-05..07: ~2 kWh lost each sunny day
        bat = self.afternoon_sun_at_1am(80)                     # 16 kWh in, 3 kWh of room for 9 kWh of spare sun
        self.assertFalse(bat["hold"])
        self.assertIn("waste ~6.00 kWh", bat["why"])

    def test_releases_when_a_dpu_is_full_in_sun_the_forecast_missed(self):
        server.cfg.update(lat=1.0)
        s = server.fetch()[0]
        s.update(maxChargeSoc=95, smartBackupMode=server.TOU)
        s["batteries"][0]["soc"] = 94                           # DPU 1 at the max (less 1%) in daylight
        sun = {"hourly": [(at(11), 0, 0)], "sunrise": "06:38", "sunset": "17:04"}  # forecast: no sun, yet it's daylight
        with mock.patch.object(server, "get_weather", return_value=sun), \
                mock.patch.object(server, "simulate_held", return_value={"soc": 94, "solar_wh": 0, "home_wh": 0, "wasted_wh": 0}):
            server.tick(at(10, 30))
        self.assertEqual(self.modes(), [server.SELF_POWERED])
        self.assertIn("full while the sun is up", server.state["decision"]["battery"]["why"])

    def test_stays_released_until_there_is_room_to_spare(self):
        # 49% + 45% of spare sun = 94%: it fits under 95%, but not under 92% (the 3% margin to hold again)
        self.assertFalse(self.afternoon_sun_at_1am(49, server.SELF_POWERED)["hold"])
        self.assertTrue(self.afternoon_sun_at_1am(49)["hold"])    # already held: a tight fit stays held

    def test_holds_off_peak_when_the_afternoon_sun_fits(self):
        self.assertTrue(self.afternoon_sun_at_1am(30)["hold"])  # 13 kWh of room: all 9 kWh fit

    def test_held_simulation_runs_the_house_from_the_enabled_dpus_after_the_hold(self):
        s = {"soc": 50, "batteries": [{"n": 1, "soc": 50, "fullCapWh": 10000, "enabled": 1},
                                      {"n": 2, "soc": 50, "fullCapWh": 10000, "enabled": 0}]}  # DPU 2 paused
        r = server.simulate_held(at(9), at(12), s, [], {9: 0.5}, {9: 0.5}, {9: 1.0}, 0.0, 20000, 20, 95,  # no sun
                                 after=(at(10), {}, 1000))
        self.assertAlmostEqual(r["home_wh"], 2000)              # 10 AM-noon at 1 kW, none before
        self.assertAlmostEqual(r["soc"], 30)                    # all of it from DPU 1: 5 kWh - 2 kWh of 10 kWh

    def test_unlearned_hours_split_the_system_estimate_between_dpus(self):
        s = {"soc": 50, "batteries": [{"n": 1, "soc": 50, "fullCapWh": 10000, "enabled": 1},
                                      {"n": 2, "soc": 50, "fullCapWh": 10000, "enabled": 1}]}
        hourly = [(at(10), 500), (at(11), 500)]                 # hour 10 learned by both, hour 9 by neither
        per_dpu = server.simulate_held(at(9), at(11), s, hourly, {10: 3.0}, {10: 1.0}, {10: 4.0}, 2.0, 20000, 20, 95)
        self.assertAlmostEqual(per_dpu["solar_wh"], 500 * 2.0 + 500 * 4.0)  # hour 9 at the system's 2 kW, not 2 x 2 kW

    def test_solar_charging_right_after_we_sent_tou_is_not_a_grid_charge(self):  # the panel may report the old mode for 15 min
        server.cfg.update(margin_min=30)
        server.state["modeSet"] = (at(10, 59), server.TOU)
        server.fetch()[0].update(smartBackupMode=server.SELF_POWERED, loadWatt=900, gridWatt=900, solarWatt=1800)
        with mock.patch.object(server, "set_solar_reserve") as sr:
            server.tick(at(11))
        self.assertEqual(self.warned(), [])
        sr.assert_not_called()

    def test_an_old_sent_mode_gives_way_to_the_panels_report(self):  # hold Off, panel put in TOU by hand
        server.cfg.update(margin_min=30, hold_mode="off")
        server.state["modeSet"] = (at(10, 40), server.SELF_POWERED)  # our last release, 20 min ago
        server.fetch()[0].update(smartBackupMode=server.TOU, loadWatt=900, gridWatt=900, solarWatt=1800)
        with mock.patch.object(server, "set_solar_reserve") as sr:
            server.tick(at(11))
        self.assertEqual(self.warned(), [])
        sr.assert_not_called()

    def test_solar_charging_a_held_battery_is_not_a_grid_charge(self):  # 2026-12-07: reset the solar reserve all morning
        server.cfg.update(margin_min=30)                       # no planned grid charge
        s = server.fetch()[0]
        s.update(smartBackupMode=server.TOU, loadWatt=900, gridWatt=900, solarWatt=1800)  # house on grid, sun into battery
        with mock.patch.object(server, "set_solar_reserve") as sr:
            server.tick(at(11))
            self.assertEqual(self.warned(), [])
            sr.assert_not_called()
            s.update(gridWatt=4900)                             # 4 kW beyond the house: the panel grid-charging
            server.tick(at(11, 1))
        self.assertEqual(len(self.warned()), 1); self.assertIn("4000 W", self.warned()[0])

    def test_a_tou_grid_charge_releases_the_hold_for_the_day(self):  # 2026-12-08: 8 kW into the battery at 2 PM
        server.cfg.update(margin_min=30)                       # no planned grid charge
        server.tick(at(6))
        self.assertEqual(self.modes(), [server.TOU])
        s = server.fetch()[0]
        s.update(loadWatt=500, gridWatt=8500, solarWatt=0)      # the panel's TOU schedule charging from the grid
        server.tick(at(6, 1))
        self.assertEqual(self.modes(), [server.TOU, server.SELF_POWERED])
        self.assertTrue(any("TOU schedule is charging" in l for l in server.state["log"]))
        s.update(gridWatt=0)                                    # Self-powered: the charge stopped
        server.tick(at(6, 30))
        self.assertEqual(self.modes(), [server.TOU, server.SELF_POWERED])  # not held in TOU again today
        server.tick(at(6, day=9))
        self.assertEqual(self.modes()[-1], server.TOU)          # held again the next day

    def test_weekend_morning_uses_the_weekend_window(self):
        server.planner.PLAN = server.planner.load_plan(SDGE)
        with mock.patch.object(server, "get_weather", return_value=None):
            server.tick(at(10, day=7))                          # Saturday 10 AM: inside the 12 AM-2 PM weekend window
        d = server.state["decision"]
        self.assertEqual((d["effective"]["offpeak_end"], d["effective"]["open"]), ("14:00", True))
        self.assertNotEqual(d["kind"], "outside")

    def test_hold_mode_dry_run_logs_but_still_grid_charges(self):
        server.cfg["hold_mode"] = "dry-run"                     # the default for a new install
        server.tick(at(6))
        self.assertEqual(self.modes(), [])
        self.assertEqual(self.sent(), [True])                   # grid charging stays automatic
        self.assertTrue(any("would hold the battery" in l for l in server.state["log"]))

    def test_dry_run_never_holds(self):
        server.cfg["mode"] = "dry-run"
        server.tick(at(6))
        self.assertEqual(self.modes(), [])
        self.assertTrue(any("would hold the battery" in l for l in server.state["log"]))

    def test_force_charge_switches_at_most_every_15_minutes(self):  # 2026-11-16: on/off every ~30 min, 5 min on
        s = server.fetch()[0]
        server.tick(at(6))                                      # short: charge
        s.update(soc=90)                                        # 8.7 kW filled the 2% buffer in 5 min
        server.tick(at(6, 5))
        self.assertEqual(self.sent(), [True])                   # kept on
        self.assertTrue(any("Keeping force charge ON until 6:15 AM" in l for l in server.state["log"]))
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)
        server.tick(at(6, 6))                                   # on standby: the usual "would", not "Keeping"
        self.assertIn("[standby] would turn force charge OFF", " ".join(server.state["log"]))
        self.assertEqual(sum("Keeping force charge" in l for l in server.state["log"]), 1)
        server.db.claim_lease("me", time.time(), server.LEASE_TTL, force=True)
        server.tick(at(6, 15))
        self.assertEqual(self.sent(), [True, False])
        s.update(soc=10)                                        # short again right away
        server.tick(at(6, 20))
        self.assertEqual(self.sent(), [True, False])            # kept off
        server.tick(at(6, 30))
        self.assertEqual(self.sent(), [True, False, True])
        s.update(soc=90)
        server.tick(at(15, 1))                                  # window over: off at once, no 15 min wait
        self.assertEqual(self.sent(), [True, False, True, False])

    def test_off_resent_while_the_panel_keeps_force_charging(self):  # 2026-11-15/16: OFF ignored, charged into peak
        s = server.fetch()[0]
        server.tick(at(14, 50))                                 # we charge
        server.tick(at(15, 1))                                  # window over: OFF
        def report(h, m):                                       # the panel's upload at h:m still shows DPU 1 on
            s["batteries"][0]["forceCharge"] = "FORCE_CHARGE_ON"
            s["reportedAt"] = at(h, m).timestamp()
        report(14, 55)                                          # an upload from before our OFF: not ignored yet
        server.tick(at(15, 7))
        self.assertEqual(self.sent(), [True, False])
        report(15, 6)                                           # made after our OFF: the panel ignored it
        server.tick(at(15, 7))
        self.assertEqual(self.sent(), [True, False, False])
        self.assertTrue(any("still force charging DPU 1" in l for l in server.state["log"]))
        report(15, 9)
        server.tick(at(15, 10))
        self.assertEqual(len(self.sent()), 3)                   # at most every 5 min
        server.tick(at(15, 12))
        self.assertEqual(len(self.sent()), 4)
        self.assertEqual(self.panel(), ["FORCE_CHARGE_OFF"] * 2)
        server.cfg["mode"] = "dry-run"                          # only the copy in control (in Auto) sends
        report(15, 19)
        server.tick(at(15, 20))
        self.assertEqual(len(self.sent()), 4)

    def test_grid_outage_stops_and_blocks_grid_charging(self):
        server.tick(at(6))                                      # charging from the grid
        server.demo["gridOnline"] = 0                           # outage: battery runs the house
        server.tick(at(6, 1))
        self.assertEqual(self.sent(), [True, False])
        self.assertEqual(server.state["decision"]["kind"], "outage")
        server.tick(at(6, 2))
        self.assertEqual(self.sent(), [True, False])            # nothing more while it's down
        server.demo["gridOnline"] = 1
        server.tick(at(6, 3))
        self.assertEqual(self.sent(), [True, False, True])      # back to the plan when the grid returns

    def test_balancing_ignores_a_partly_learned_dpu1_profile(self):
        s = server.fetch()[0]
        hourly = [(at(h), 500 if 8 <= h <= 17 else 0) for h in range(1, 24)]   # sunny until 5 PM
        partial = server.run_balance(s, server.effective(s), at(8, 30), hourly, True, {8: 0.5})   # only 8 AM learned
        self.assertNotIn("little sun", partial["why"])
        full = {h: 0.0001 for h in range(7, 17)}                                 # every daylight hour learned, tiny
        self.assertIn("little sun", server.run_balance(s, server.effective(s), at(8, 30), hourly, True, full)["why"])

    def test_day_battery_change_uses_wh_and_skips_downtime(self):
        r = lambda m, soc, wh=None, h=9: server.db.add_reading(at(h, m, day=4).timestamp(), soc, 0, 0, 0, 0, 0, remain_wh=wh)
        r(0, 10); r(1, 10, 3000); r(2, 11, 3100)     # before the upgrade no Wh: % used; then Wh: +0.1 kWh
        r(2, 7, 2000, h=11)                            # 2 h later (app was down): that drop isn't counted
        self.assertAlmostEqual(server.day_data(at(9, day=4).date(), at(12), 30720)["report"]["stored_kwh"], 0.1)

    def test_range_totals_each_day(self):
        r = lambda d, h, m, soc, solar: server.db.add_reading(at(h, m, day=d).timestamp(), soc, solar, 1000, 500, 0, 0)
        r(4, 12, 0, 40, 2000); r(4, 12, 1, 60, 2000); r(4, 12, 2, 50, 0)   # two minutes: 2 kW solar, 1 kW home, 0.5 kW grid
        r(5, 23, 58, 70, 0); r(6, 0, 0, 80, 0)                              # a reading just before midnight isn't carried into the next day
        d4, d5, d6 = server.range_data(at(0, day=4).date(), 3)
        self.assertEqual([round(x, 3) for x in d4["kwh"]], [0.07, 0.03, 0.02])   # rounded to 0.01 kWh
        self.assertEqual(d4["soc"], [40, 60, 50])
        self.assertEqual((d5["kwh"], d5["soc"], d6["soc"]), ([0, 0, 0], [70, 70, 70], [80, 80, 80]))

    def test_measured_solar_per_hour_for_the_forecast_chart(self):
        r = lambda h, m, w: server.db.add_reading(at(h, m).timestamp(), 50, w, 0, 0, 0, 0)
        for m in range(0, 60, 5):
            r(9, m, 2000)                                      # 9 AM: 2 kW for the whole hour
        for m in (0, 5, 10):
            r(10, m, 1000)
        r(10, 15, 0)                                           # 10 AM: 1 kW for the 15 minutes with readings
        r(8, 0, 500)                                           # 8 AM: one reading, nothing after it: no data, not 0
        self.assertEqual(server.today_solar_kw(at(10, 30)), {9: 2.0, 10: 1.0})
        self.assertNotIn(10, server.today_solar_kw(at(10, 2)))  # 2 minutes in: too early to show

    def test_forecast_chart_runs_until_sunset(self):
        server.cfg.update(lat=1.0)
        wx = {"hourly": [(at(h), 300 if 9 <= h <= 16 else 0, 0) for h in range(1, 24)], "sunrise": "06:38", "sunset": "17:04"}
        with mock.patch.object(server, "get_weather", return_value=wx):
            server.tick(at(12))
        hours = [f["hour"] for f in server.state["decision"]["forecast"]]
        self.assertEqual(hours, [f"{h:02}" for h in range(6, 18)])  # 6 AM (sunrise 6:38) to 5 PM (sunset 5:04), zero-sun hours too

    def test_chart_profile_ignores_todays_readings(self):
        for day, w in ((5, 300), (6, 900)):                    # yesterday 300 W per DPU at 500 W/m2, today 900 W
            for m in range(25):
                server.db.add_reading(at(10, m, day=day).timestamp(), 50, 2 * w, 0, 0, 500, 0, w, w, 50, 50)
        midnight = at(0).timestamp()
        self.assertAlmostEqual(server.dpu_profiles(at(12), 95, midnight)[0][10], 0.6)   # yesterday only: 300/500
        self.assertAlmostEqual(server.dpu_profiles(at(12), 95)[0][10], 1.2)             # planner: both days

    def test_panel_read_again_soon_after_a_command(self):
        class Stop(BaseException):
            pass
        calls = []

        def fake_tick():
            calls.append(time.monotonic())
            if len(calls) == 1:
                server.set_force_charge(server.fetch()[0], True)   # a command in the first poll...
            else:
                raise Stop

        with mock.patch.object(server, "tick", fake_tick), mock.patch.object(server, "REREAD_S", 0.05):
            with self.assertRaises(Stop):
                server.loop()
        self.assertLess(calls[1] - calls[0], 5)                    # ...reads again in seconds, not POLL_S (60)

    def test_frozen_panel_warning_is_shown_plainly(self):
        class Stop(BaseException):
            pass
        stale = server.PanelStale("Panel data is frozen: last reported at 4:12 PM")
        with mock.patch.object(server, "tick", side_effect=stale), \
             mock.patch.object(server.wake, "wait", side_effect=Stop):
            with self.assertRaises(Stop):
                server.loop()
        self.assertEqual(server.state["error"], "Panel data is frozen: last reported at 4:12 PM")   # no "RuntimeError:" prefix

    def test_failed_polls_are_logged_once_per_stretch(self):
        class Stop(BaseException):
            pass
        stale = server.PanelStale("Panel data is frozen: last reported at 4:12 PM")
        with mock.patch.object(server, "tick", side_effect=[stale, stale, RuntimeError("EcoFlow API error 1"), None]), \
             mock.patch.object(server.wake, "wait", side_effect=[None] * 3 + [Stop]), \
             mock.patch.object(server, "log") as log:
            with self.assertRaises(Stop):
                server.loop()
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertEqual(len(msgs), 2)                     # one line when it starts, one when it recovers; not one per minute
        self.assertRegex(msgs[0], r"^Poll failed \(readings may have a gap until it recovers\): Panel data is frozen")
        self.assertRegex(msgs[1], r"^Polling recovered: 3 polls failed since \d+:\d\d [AP]M "
                                  r"\(panel not reporting ×2, RuntimeError ×1\)")

    def test_savings_stored_per_day_and_totalled(self):
        for d in (4, 5):                                   # 1 kW house on solar for 5 min, off-peak, two days
            for m in (0, 5):
                server.db.add_reading(at(9, m, day=d).timestamp(), 50, 1000, 1000, 0, 0, 0)
        server.db.add_reading(at(9, day=6).timestamp(), 50, 0, 0, 0, 0, 0)   # today: nothing used yet
        with mock.patch.object(server, "day_data", wraps=server.day_data) as dd:
            sv = server.refresh_savings(at(12), 30720)
            first = dd.call_count
            server.refresh_savings(at(12, 1), 30720)
            self.assertEqual(dd.call_count - first, 4)     # past days with readings aren't recomputed (only days 1-3 and 6 are)
        kwh = 1000 * 300 / 3.6e6                           # 5 min at 1 kW
        day = round(kwh * 0.22558, 3)                      # EV2-A winter off-peak, as stored (3 decimals)
        self.assertEqual([(d, v, round(k, 3)) for d, v, k, *_ in server.db.daily_savings()],
                         [("2026-11-04", day, round(kwh, 3)), ("2026-11-05", day, round(kwh, 3)), ("2026-11-06", 0.0, 0.0)])
        self.assertEqual((sv["today"], sv["total"], sv["allTime"], sv["days"]), (0.0, round(2 * day, 2), round(2 * day, 2), 3))
        self.assertEqual((sv["monthWithout"], sv["monthGrid"]), (round(2 * day, 2), 0.0))

    def test_records_solar_and_level_per_dpu(self):
        server.fetch()
        server.demo["batteries"][0].update(solarWatt=420, soc=55)
        server.demo["batteries"][1].update(solarWatt=1300, soc=40)
        server.tick(at(10))
        self.assertEqual(server.db.readings_since(0)[-1][5:], (420, 1300))
        self.assertEqual(server.db.conn.execute("SELECT soc1, soc2 FROM readings").fetchone(), (55, 40))

    def test_balancing_pauses_dpu2_only_in_auto(self):
        server.cfg.update(margin_min=30, bal_mode="dry-run")    # no grid charge at 1 AM
        server.fetch()
        server.demo["batteries"][0]["soc"] = 95
        server.tick(at(1))
        self.assertEqual(self.dpu2.call_count, 0)
        server.cfg["bal_mode"] = "auto"
        server.tick(at(1, 1))
        self.dpu2.assert_called_once_with(2, False)
        self.assertEqual(server.cfg["bal_paused"], 2)

    def test_gusts_over_20_mph_raise_the_reserves_and_calm_sets_them_back(self):
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.fetch()
        windy = {"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(h), 21 if h == 20 else 10) for h in range(24)]}
        calm = {**windy, "gusts": [(at(h), 20) for h in range(24)]}  # 20 is not over the limit
        with mock.patch.object(server, "set_solar_reserve", wraps=server.set_solar_reserve) as sr:
            with mock.patch.object(server, "get_weather", return_value=windy):
                server.tick(at(1))
                server.tick(at(1, 1))                          # already raised: nothing resent
            self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (50, 60))
            self.assertEqual((self.reserves(), sr.call_args_list), ([50], [mock.call(60)]))
            self.assertEqual(server.state["decision"]["battery"]["floor"], 60)
            self.assertIn("21 mph", server.state["decision"]["battery"]["wind"])
            self.assertTrue(server.cfg["wind_held"])
            with mock.patch.object(server, "get_weather", return_value=calm):
                server.tick(at(2))
                server.tick(at(2, 1))                          # set back once, not every minute
            self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (20, 20))
            self.assertEqual(self.reserves(), [50, 20])
            self.assertFalse(server.cfg["wind_held"])

    def test_wind_at_peak_never_raises_the_reserves_above_the_battery(self):  # 2026-12-23: 4.8 kWh bought at peak
        s = {"soc": 35, "backupReserveSoc": 20, "solarReserveSoc": 20}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts to 23 mph", at(18), True, True)
            server.run_wind(s, 60, "gusts to 23 mph", at(18, 30), True, True)
        br.assert_not_called()
        sr.assert_not_called()
        self.assertFalse(server.cfg["wind_held"])
        self.assertEqual(sum("not raising the reserves at peak" in l for l in server.state["log"]), 1)  # once

    def test_wind_at_peak_keeps_the_solar_reserve_at_the_backup_reserve(self):
        s = {"soc": 55, "backupReserveSoc": 20, "solarReserveSoc": 20}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts", at(17), True, True)  # battery above 50%: the house can use it down to there
        br.assert_called_once_with(s, 50)
        sr.assert_called_once_with(50)

    def test_wind_held_off_peak_lowers_the_solar_reserve_at_peak(self):  # 60% would grid-charge as the battery drains
        server.cfg["wind_held"] = True
        s = {"soc": 70, "backupReserveSoc": 50, "solarReserveSoc": 60}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts", at(14), True, True)  # off-peak: 60% stays
            sr.assert_not_called()
            server.run_wind(s, 60, "gusts", at(16), True, True)
        br.assert_not_called()
        sr.assert_called_once_with(50)

    def test_wind_raise_from_before_3_pm_is_set_back_when_the_battery_is_below_it(self):  # review: still charging at 3 PM
        server.cfg["wind_held"] = True
        s = {"soc": 44, "backupReserveSoc": 50, "solarReserveSoc": 60}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts", at(15), True, True)
        br.assert_called_once_with(s, 20)
        sr.assert_called_once_with(20)

    def test_wind_at_peak_never_lowers_the_solar_reserve_to_above_the_battery(self):  # review: 60 -> 50 with 35%
        server.cfg["wind_held"] = True
        s = {"soc": 35, "backupReserveSoc": 20, "solarReserveSoc": 60}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts", at(18), True, True)
        br.assert_not_called()
        sr.assert_called_once_with(20)

    def test_skipped_wind_at_peak_shows_the_outage_floor(self):
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.fetch()
        for b in server.demo["batteries"]:
            b["soc"] = 35
        windy = {"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(h), 30) for h in range(24)]}
        with mock.patch.object(server, "get_weather", return_value=windy):
            server.tick(at(18))
        self.assertEqual(server.state["decision"]["battery"]["floor"], 20)
        self.assertEqual(self.reserves(), [])

    def test_grid_charge_for_wind_at_peak_is_a_warning(self):
        server.cfg.update(wind_held=True)
        s = {"gridWatt": 4000, "loadWatt": 500, "solarWatt": 0, "gridOnline": 1, "soc": 55, "solarReserveSoc": 60}
        server.note_grid_charge(s, at(19), False, True, 60)
        self.assertTrue(any("Warning" in l for l in server.state["log"]))

    def test_storm_mode_fills_and_holds_the_battery_with_both_dpus_on(self):
        server.cfg.update(storm_mode=True, bal_mode="auto", bal_paused=2)
        server.fetch()
        server.demo.update(gridOnline=1, maxChargeSoc=95, smartBackupMode=server.SELF_POWERED)
        for b, soc in zip(server.demo["batteries"], (95, 75)):  # DPU 1 full in the sun: normally released, DPU 2 paused
            b["soc"] = soc
        server.demo["batteries"][1]["enabled"] = 0
        sunny = {"hourly": [(at(h), 600, 0) for h in range(8, 17)], "sunrise": "06:38", "sunset": "17:04", "gusts": []}
        server.state["touCharged"] = at(12).date()  # no reason to release it in storm mode
        with mock.patch.object(server, "get_weather", return_value=sunny):
            server.tick(at(12))
            self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (50, 95))
            self.assertEqual(self.modes(), [server.TOU])
            self.assertEqual([c.args for c in self.dpu2.call_args_list], [(2, True)])
            server.demo["soc"] = 90
            server.tick(at(15))                                # expensive: the battery runs the house, no grid charging
            self.assertEqual(self.modes()[-1], server.SELF_POWERED)
            self.assertEqual(server.demo["solarReserveSoc"], 50)

    def test_storm_mode_off_sets_the_reserves_back(self):
        server.cfg.update(storm_mode=False, wind_held="storm")
        s = {"soc": 95, "backupReserveSoc": 50, "solarReserveSoc": 95}
        with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 60, "gusts", at(10), True, True)  # still windy, off-peak: down to the wind reserve
            br.assert_not_called()
            sr.assert_called_once_with(60)
            server.cfg["wind_held"] = "storm"
            server.run_wind(s, 20, None, at(10), True, True)     # calm: down to the outage reserve
            br.assert_called_once_with(s, 20)
            sr.assert_called_with(20)
        self.assertFalse(server.cfg["wind_held"])
        self.assertTrue(any("Storm mode is off" in l for l in server.state["log"]))

    def test_reserves_are_lowered_at_3_pm_without_the_15_minute_wait(self):
        server.cfg["storm_mode"] = True
        s = {"soc": 90, "backupReserveSoc": 50, "solarReserveSoc": 20}
        with mock.patch.object(server, "set_solar_reserve") as sr:
            server.run_wind(s, 95, "storm", at(14, 55), True, True)
            s["solarReserveSoc"] = 95
            server.run_wind(s, 95, "storm", at(14, 59), True, True)
            server.run_wind(s, 95, "storm", at(15), True, True)
            server.run_wind(s, 95, "storm", at(15, 1), True, True)  # the panel hasn't reported it yet: don't resend
        self.assertEqual([c.args for c in sr.call_args_list], [(95,), (50,)])

    def test_leaving_auto_sets_raised_reserves_back(self):  # else the panel grid-charges to 95% at peak
        for mode in ("off", "dry-run"):
            server.cfg.update(mode=mode, storm_mode=True, wind_held="storm")
            s = {"soc": 80, "backupReserveSoc": 50, "solarReserveSoc": 95}
            with mock.patch.object(server, "set_reserve") as br, mock.patch.object(server, "set_solar_reserve") as sr:
                server.run_wind(s, 95, "storm", at(11), False, True)
                server.run_wind(s, 95, "storm", at(11, 1), False, True)
            br.assert_called_once_with(s, 20)
            sr.assert_called_once_with(20)

    def test_storm_mode_keeps_holding_when_the_panel_charges_by_itself(self):
        server.cfg.update(storm_mode=True, margin_min=30)
        server.fetch()
        server.demo.update(gridOnline=1, soc=100, smartBackupMode=server.TOU, gridWatt=6000, loadWatt=500)
        for b in server.demo["batteries"]:
            b["soc"] = 100
        server.tick(at(2))
        self.assertIsNotNone(server.state["unplannedCharge"])
        self.assertTrue(server.state["decision"]["battery"]["hold"])
        self.assertIsNone(server.state.get("touCharged"))

    def test_wind_counts_only_the_next_24_hours(self):  # the forecast also holds yesterday's gusts (past_days=1)
        w = {"gusts": [(at(11), 40), (at(13, day=7), 40)]}     # 1 h ago and 25 h ahead
        self.assertEqual(server.outage_floor(at(12), w), (20, None))
        self.assertEqual(server.outage_floor(at(12), {"gusts": [(at(13), 21)]})[0], 60)

    def test_clearing_the_location_sets_wind_reserves_back(self):
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.fetch()
        with mock.patch.object(server, "get_weather", return_value={"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(5), 40)]}):
            server.tick(at(1))
        server.cfg.update(lat=0.0, lon=0.0)
        server.tick(at(2))                                     # no location: no forecast, and the rule is off
        self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (20, 20))

    def test_wind_rule_waits_for_control(self):
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)  # another copy is in control
        windy = {"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(5), 40)]}
        with mock.patch.object(server, "get_weather", return_value=windy):
            server.tick(at(1))
        self.assertEqual(self.reserves(), [])
        self.assertFalse(server.cfg["wind_held"])

    def test_wind_reserves_set_back_after_losing_control(self):  # review: they stayed at 60% for good
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.fetch()
        windy = {"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(5), 40)]}
        with mock.patch.object(server, "get_weather", return_value=windy):
            server.tick(at(1))
        server.db.claim_lease("other", time.time(), server.LEASE_TTL, force=True)  # another copy takes control
        with mock.patch.object(server, "get_weather", return_value=None):          # restart, no forecast yet
            server.tick(at(2))
        self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (50, 60))  # kept
        with mock.patch.object(server, "get_weather", return_value={**windy, "gusts": [(at(5), 5)]}):
            server.tick(at(3))
        self.assertEqual((server.demo["backupReserveSoc"], server.demo["solarReserveSoc"]), (20, 20))
        self.assertFalse(server.cfg["wind_held"])

    def test_grid_running_the_house_in_self_powered_is_not_a_grid_charge(self):  # 2026-12-09: battery at its reserve
        s = {"gridWatt": 770, "loadWatt": 770, "solarWatt": 2100, "gridOnline": 1, "soc": 63, "solarReserveSoc": 95,
             "smartBackupMode": server.SELF_POWERED}
        with mock.patch.object(server, "set_solar_reserve") as sr:
            server.note_grid_charge(s, at(11), False, True, 20)
        self.assertEqual(self.warned(), [])
        sr.assert_not_called()

    def test_warns_when_the_backup_reserve_stays_up_after_the_wind(self):  # 2026-12-09: left at 50%
        server.cfg.update(margin_min=30, hold_mode="dry-run", lat=1.0)
        server.fetch()
        windy = {"hourly": [], "sunrise": "06:38", "sunset": "17:04", "gusts": [(at(5), 40)]}
        with mock.patch.object(server, "get_weather", return_value=windy):
            server.tick(at(1))
        calm = {**windy, "gusts": [(at(5), 5)]}
        with mock.patch.object(server, "get_weather", return_value=calm), mock.patch.object(server, "set_reserve"):
            server.tick(at(2))                                 # set back, but the panel ignores it: still 50%
            server.tick(at(2, 14))
            self.assertFalse(any("still 50%" in l for l in server.state["log"]))  # it may not have reported yet
            server.tick(at(2, 15))
            server.tick(at(2, 30))
        self.assertEqual(sum("backup reserve is still 50%" in l for l in server.state["log"]), 1)

    def test_grid_charge_to_the_wind_reserve_is_not_a_warning(self):
        server.cfg.update(wind_held=True)
        s = {"gridWatt": 4000, "loadWatt": 500, "solarWatt": 0, "gridOnline": 1, "soc": 55, "solarReserveSoc": 60}
        server.note_grid_charge(s, at(1), False, True, 60)
        self.assertFalse(any("Warning" in l for l in server.state["log"]))
        server.note_grid_charge({**s, "soc": 61}, at(1, 30), False, True, 60)  # above it: a real unplanned charge
        self.assertTrue(any("Warning" in l for l in server.state["log"]))

    def test_a_failing_write_still_resends_off(self):  # audit: a DPU/reserve error skipped resend_off
        server.fetch()
        for b in server.demo["batteries"]:
            b["forceCharge"] = "FORCE_CHARGE_ON"               # panel ignored our OFF
        server.state["leader"] = True                          # already in control: don't adopt the panel's ON
        with mock.patch.object(server, "run_hold", side_effect=RuntimeError("EcoFlow API error 1")):
            with self.assertRaises(RuntimeError):
                server.tick(at(17))
        self.assertEqual(self.sent(), [False])

    def test_off_peak_window_matches_the_tariff(self):
        end = server.datetime.combine(at(0).date(), server.datetime.strptime(server.charge_window()["offpeak_end"], "%H:%M").time(), server.TZ)
        self.assertEqual(server.tou_period(end - server.timedelta(minutes=1))[0], "off-peak")
        self.assertNotEqual(server.tou_period(end)[0], "off-peak")

    def test_unplanned_grid_charge_resets_the_panels_solar_reserve(self):
        server.cfg.update(margin_min=30)                       # no planned grid charge at 1 AM
        server.fetch()
        server.demo.update(gridWatt=4000, loadWatt=500, solarWatt=0, solarReserveSoc=95)  # panel charging toward 95%
        with mock.patch.object(server, "set_solar_reserve", wraps=server.set_solar_reserve) as sr:
            server.tick(at(1))
            sr.assert_called_once_with(20)                     # back to the outage reserve
            self.assertEqual(server.demo["solarReserveSoc"], 20)
            self.assertTrue(any("solar reserve 95% -> 20%" in l for l in server.state["log"]))
            server.demo["solarReserveSoc"] = 95                # panel raises it again
            server.tick(at(1, 5))
            self.assertEqual(sr.call_count, 1)                 # at most once per 15 min (the panel's report cadence)
            server.tick(at(1, 16))
            self.assertEqual(sr.call_count, 2)
            server.cfg["mode"] = "dry-run"
            server.demo["solarReserveSoc"] = 95
            server.tick(at(1, 40))
            self.assertEqual(sr.call_count, 2)                 # only the copy in control on Auto sends

    def test_pause_sends_2_which_the_panel_takes_as_off(self):
        with mock.patch.object(server, "DEMO", False), mock.patch.object(server, "api") as api:
            server.set_dpu(2, False)
            server.set_dpu(2, True)
        self.assertEqual([c.args[1] for c in api.set_shp2.call_args_list], [{"ch2EnableSet": 2}, {"ch2EnableSet": 1}])

    def test_resends_a_pause_the_panel_has_not_taken(self):
        server.cfg.update(margin_min=30, bal_mode="auto")       # no grid charge at 1 AM
        server.fetch()
        b1, b2 = server.demo["batteries"]
        b1["soc"], b2["soc"] = 95, 90
        server.tick(at(1))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(2, False)])
        b2["enabled"] = 1                                      # the panel ignored it
        server.tick(at(1, server.RESEND_S // 60 - 1))
        self.assertEqual(self.dpu2.call_count, 1)              # not before RESEND_S
        server.tick(at(1, server.RESEND_S // 60))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(2, False), (2, False)])
        self.assertIn("DPU 2 still on: sent the pause again", "\n".join(server.state["log"]))
        b2["enabled"] = 0
        server.tick(at(1, 2 * server.RESEND_S // 60))          # taken now: nothing more to send
        self.assertEqual(self.dpu2.call_count, 2)

    def test_resends_a_resume_the_panel_has_not_taken(self):  # else DPU 2 stays off through an outage
        server.cfg.update(margin_min=30, bal_mode="auto", storm_mode=True, bal_paused=2)
        server.fetch()
        b1, b2 = server.demo["batteries"]
        server.demo["soc"] = b1["soc"] = b2["soc"] = 100       # full: no grid charge at 1 AM
        b2["enabled"] = 0
        server.tick(at(1))
        b2["enabled"] = 0                                      # the panel ignored it
        server.tick(at(1, 4))
        self.assertEqual(self.dpu2.call_count, 1)              # not before RESEND_S
        server.tick(at(1, 5))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(2, True), (2, True)])
        server.demo["reportedAt"] = at(1, 4).timestamp()       # on, but in a report from before our last send
        server.tick(at(1, 6))
        self.assertEqual(server.cfg["bal_resume"], 2)
        server.demo["reportedAt"] = at(1, 7).timestamp()
        server.tick(at(1, 7))
        self.assertEqual(server.cfg["bal_resume"], 0)
        b2["enabled"] = 0                                      # now turned off in the EcoFlow app: leave it
        server.tick(at(1, 15))
        self.assertEqual(self.dpu2.call_count, 2)

    def test_never_pauses_one_dpu_while_the_other_is_still_off(self):
        server.cfg.update(margin_min=30, bal_mode="auto", bal_resume=1)
        server.fetch()
        b1, b2 = server.demo["batteries"]
        b1["soc"], b2["soc"], b1["enabled"] = 90, 60, 0        # wants to pause DPU 2; DPU 1 isn't back yet
        server.tick(at(1))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(1, True)])
        server.tick(at(1, 1))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(1, True), (2, False)])

    def test_balancing_keeps_dpus_within_ten_percent(self):
        server.cfg.update(margin_min=30, bal_mode="auto")       # no grid charge at 1 AM
        server.fetch()
        b1, b2 = server.demo["batteries"]
        b1["soc"], b2["soc"] = 50, 60                          # DPU 2 10% fuller: pause DPU 1
        server.tick(at(1))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(1, False)])
        self.assertEqual(server.cfg["bal_paused"], 1)
        b1["soc"], b2["soc"] = 50, 49                          # within 3%: resume DPU 1
        server.tick(at(1, 1))
        self.assertEqual([c.args for c in self.dpu2.call_args_list], [(1, False), (1, True)])
        self.assertEqual(server.cfg["bal_paused"], 0)
        server.cfg["bal_paused"] = 1                           # paused DPU 1, then DPU 1 ends up 10% fuller
        b1["soc"], b2["soc"] = 70, 60
        server.tick(at(1, 2))                                  # resume DPU 1 before pausing DPU 2, never both off
        self.assertEqual([c.args for c in self.dpu2.call_args_list][2:], [(1, True), (2, False)])
        self.assertEqual(server.cfg["bal_paused"], 2)


class HttpServer(Base):  # starts the real handler; no tests of its own
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def post(self, path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)



class Http(HttpServer):
    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.httpd.server_port}{path}") as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_day_report_for_a_chosen_date(self):
        for m in (0, 1, 2):  # 9:00-9:02 AM: 1 kW house, 600 W solar, 400 W grid
            server.db.add_reading(at(9, m, day=5).timestamp(), 50, 600, 1000, 400, 300, 0)
        code, r = self.get("/api/day?date=2026-11-05")
        self.assertEqual((code, r["date"], r["readings"], r["first"]), (200, "2026-11-05", 3, "2026-11-05"))
        self.assertAlmostEqual(r["report"]["solar_home"], 1.2 / 60, places=3)    # 2 min x 600 W
        self.assertAlmostEqual(r["report"]["grid_kwh"]["off-peak"], 0.8 / 60, places=3)
        self.assertEqual(len(r["hourly"]), 24)                                     # a past day shows all hours
        self.assertEqual(r["soc"], [[540, 50], [541, 50], [542, 50]])             # battery level by minute of day
        self.assertEqual(self.get("/api/day?date=2026-13-40")[0], 400)

    def test_state_with_times_in_it_still_loads(self):  # 2026-11-15: a grid-charge start time made /api/state a 502
        server.state["unplannedCharge"] = at(15, 0)
        server.state["touCharged"] = at(15, 0).date()  # 2026-12-12: a plain date (TOU charge day) did the same
        code, r = self.get("/api/state")
        self.assertEqual((code, r["unplannedCharge"], r["touCharged"]), (200, at(15, 0).isoformat(), at(15, 0).date().isoformat()))
        server.state.pop("unplannedCharge"); server.state.pop("touCharged")
        self.assertEqual(self.get("/api/day?date=2026-11-04")[1]["readings"], 0)

    def test_healthz_fails_when_state_cannot_be_served(self):  # 2026-12-12: /api/state crashed for hours while Docker said healthy
        self.assertEqual(self.get("/healthz"), (200, {"ok": True}))
        server.state["broken"] = object()
        try:
            self.assertEqual(self.get("/healthz"), (500, {"ok": False, "error": "TypeError"}))  # error type only: no login needed here
        finally:
            server.state.pop("broken")

    def test_storm_mode_switch_changes_the_reserves_at_once(self):
        server.fetch()
        now = datetime.now(TZ)
        server.state["windSet"] = now                          # we wrote the reserves a moment ago
        with mock.patch.object(server, "tick"):
            self.post("/api/config", {"storm_mode": True})
        self.assertIsNone(server.state["windSet"])

    def test_leaving_auto_stops_our_own_force_charge(self):
        server.fetch()
        server.state.update(status=server.demo, leader=True)
        server.cfg["charging_by_us"] = True
        with mock.patch.object(server, "set_force_charge", side_effect=RuntimeError("EcoFlow is down")):
            self.assertEqual(self.post("/api/config", {"mode": "off"})[0], 400)
        self.assertEqual(server.cfg["mode"], "auto")           # not stopped: still in Auto, which will stop it
        self.assertEqual(self.post("/api/config", {"mode": "off"})[0], 200)
        self.assertEqual(self.panel(), ["FORCE_CHARGE_OFF"] * 2)
        self.assertFalse(server.cfg["charging_by_us"])

    def test_storm_mode_is_a_true_or_false_setting(self):
        self.assertEqual(self.post("/api/config", {"storm_mode": "on"})[0], 400)
        self.assertEqual(self.post("/api/config", {"storm_mode": True})[0], 200)
        self.assertIs(server.cfg["storm_mode"], True)
        self.assertEqual(json.loads(server.CONFIG_FILE.read_text())["storm_mode"], True)

    def test_rejected_save_changes_nothing(self):
        code, r = self.post("/api/config", {"min_soc": 70, "bal_full_soc": 50})  # resume 75 >= pause 50
        self.assertEqual(code, 400)
        self.assertEqual((server.cfg["min_soc"], server.cfg["bal_full_soc"]), (60, 90))

    def test_rate_plan_is_checked_before_anything_is_saved(self):
        code, r = self.get("/api/state")
        plan = r["rate_plan"]
        self.assertEqual(plan["name"], "PG&E EV2-A")
        self.assertNotIn("by_hour", plan)                                          # only what the file holds
        overlap = {**plan, "hours": {"peak": [[16, 21]], "part-peak": [[15, 17]]}}
        for bad, words in ((json.dumps(overlap), "hour 16 is in both"), ("{oops", "not valid JSON")):
            code, r = self.post("/api/config", {"min_soc": 70, "rate_plan": bad})
            self.assertEqual(code, 400); self.assertIn(words, r["error"])
        self.assertEqual(server.cfg["min_soc"], 60)                                # nothing applied
        self.assertFalse(server.PLAN_FILE.exists())
        self.assertEqual(server.planner.PLAN["name"], "PG&E EV2-A")

    def test_valid_rate_plan_is_saved_and_used_at_once(self):
        plan = {"name": "Evening peak", "timezone": "America/New_York", "summer_months": [],
                "hours": {"on-peak": [[16, 21]]}, "prices": {"winter": {"off-peak": 0.1, "on-peak": 0.4}}}
        code, r = self.post("/api/config", {"min_soc": 65, "rate_plan": json.dumps(plan)})
        self.assertEqual((code, r), (200, {"ok": True}))
        self.assertEqual(json.loads(server.PLAN_FILE.read_text()), plan)          # survives a restart
        self.assertEqual(server.charge_window(), {"offpeak_start": "21:00", "offpeak_end": "16:00"})
        self.assertEqual(server.TZ.key, "America/New_York")
        self.assertEqual(self.get("/api/state")[1]["rate_plan"], plan)
        self.assertTrue(any("Rate plan changed to Evening peak: cheap window 9 PM-4 PM" in l for l in server.state["log"]))

    def test_unchanged_rate_plan_writes_no_file(self):                             # every Save sends the box
        plan = self.get("/api/state")[1]["rate_plan"]
        self.assertEqual(self.post("/api/config", {"min_soc": 65, "rate_plan": json.dumps(plan)})[0], 200)
        self.assertFalse(server.PLAN_FILE.exists())                                # default file stays in charge

    def test_save_succeeds_even_if_panel_read_fails(self):
        with mock.patch.object(server, "fetch", side_effect=RuntimeError("EcoFlow down")):
            code, r = self.post("/api/config", {"min_soc": 65})
        self.assertEqual((code, r), (200, {"ok": True}))
        self.assertEqual(json.loads(server.CONFIG_FILE.read_text())["min_soc"], 65)
        self.assertIn("EcoFlow down", server.state["error"])


class ConfigFile(Base):
    def test_interrupted_save_keeps_the_old_settings(self):  # audit: write_text empties the file before writing
        server.save_cfg()

        def killed_mid_write(path, *a, **k):  # the file is opened (emptied), then the process dies
            open(path, "w").close()
            raise OSError("killed")
        server.cfg["min_soc"] = 70
        with mock.patch.object(Path, "write_text", killed_mid_write), self.assertRaises(OSError):
            server.save_cfg()
        self.assertEqual(json.loads(server.CONFIG_FILE.read_text())["min_soc"], 60)


class SignIn(HttpServer):
    def setUp(self):
        super().setUp()
        server.USER, server.PASSWORD = "mch", "pw"
        self.addCleanup(setattr, server, "PASSWORD", "")

    def req(self, method, path, body=None, headers=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read().decode()
        c.close()
        return out

    def login(self, pw, headers=None):
        return self.req("POST", "/login", f"user=mch&password={pw}",
                        {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})

    def test_sign_in_page_instead_of_popup(self):
        code, h, body = self.req("GET", "/")
        self.assertEqual(code, 200); self.assertIn("Sign in", body); self.assertNotIn("WWW-Authenticate", h)
        self.assertEqual(self.req("GET", "/api/state")[0], 401)

    def test_wrong_basic_auth_waits(self):  # audit: only /login was slowed, and per connection
        with mock.patch.object(server.time, "sleep") as sleep:
            bad = "Basic " + server.base64.b64encode(b"mch:nope").decode()
            self.assertFalse(server.authorized(bad))
            sleep.assert_called_once_with(1)
            self.assertFalse(server.authorized(""))          # first visit, no password sent: no wait
            self.assertTrue(server.authorized("Basic " + server.base64.b64encode(b"mch:pw").decode()))
            self.assertEqual(sleep.call_count, 1)

    def test_wrong_password_no_cookie(self):
        code, h, _ = self.login("nope")
        self.assertEqual(code, 401); self.assertNotIn("Set-Cookie", h)

    def test_cookie_keeps_you_signed_in(self):
        code, h, _ = self.login("pw", {"X-Forwarded-Proto": "https"})
        self.assertEqual(code, 303)
        cookie = h["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Lax", "Secure", "Max-Age=31536000"):
            self.assertIn(flag, cookie)
        session = cookie.split(";")[0]
        self.assertEqual(self.req("GET", "/api/state", headers={"Cookie": session})[0], 200)
        tampered = session[:-1] + ("1" if session[-1] == "0" else "0")  # always differs from the real signature
        self.assertEqual(self.req("GET", "/api/state", headers={"Cookie": tampered})[0], 401)

    def test_non_ascii_password_signs_in(self):  # audit: compare_digest raised TypeError on "ä"
        server.PASSWORD = "pässwörd"
        self.assertEqual(self.login(urllib.parse.quote("pässwörd"))[0], 303)
        self.assertEqual(self.login("nope")[0], 401)
        self.assertTrue(server.authorized("Basic " + server.base64.b64encode("mch:pässwörd".encode()).decode()))

    def test_no_password_refuses_requests_through_a_proxy(self):  # audit: 127.0.0.1 behind Caddy/nginx was open
        server.PASSWORD = ""
        self.assertEqual(self.req("GET", "/api/state")[0], 200)                                     # same machine
        for proxy in ({"X-Forwarded-For": "1.2.3.4"}, {"Forwarded": "for=1.2.3.4"}, {"X-Real-IP": "1.2.3.4"}):  # review
            self.assertEqual(self.req("GET", "/api/state", headers=proxy)[0], 401, proxy)
        self.assertEqual(self.req("POST", "/api/force", '{"on": true}', {"Content-Type": "application/json",
                                                                         "X-Forwarded-For": "1.2.3.4"})[0], 401)
        with mock.patch.object(server.time, "sleep") as sleep:  # review: said "wrong password" when none is set
            code, _, body = self.login("", {"X-Forwarded-For": "1.2.3.4"})
        self.assertEqual(code, 401); self.assertIn("DASHBOARD_PASSWORD", body); sleep.assert_not_called()

    def test_expired_or_old_password_session_rejected(self):
        old = "hp_session=" + server.make_session(now=time.time() - 400 * 86400)
        self.assertFalse(server.valid_session(old))
        current = "hp_session=" + server.make_session()
        server.PASSWORD = "changed"
        self.assertFalse(server.valid_session(current))  # changing the password signs everyone out


class PanelData(unittest.TestCase):
    def test_real_panel_shape(self):
        # Trimmed from a real SHP2 + 2 DPU quota: pd303_mc. prefixes, flat dotted keys, empty slot 3 with fullCap 0.
        raw = {
            "backupIncreInfo.backupBatPer": 12, "backupIncreInfo.backupFullCap": 30720,
            "pd303_mc.backupIncreInfo.Energy1Info.batteryPercentage": 13, "pd303_mc.backupIncreInfo.Energy1Info.devInfo.fullCap": 18432,
            "pd303_mc.backupIncreInfo.Energy2Info.batteryPercentage": 10, "pd303_mc.backupIncreInfo.Energy2Info.devInfo.fullCap": 12288,
            "pd303_mc.backupIncreInfo.Energy3Info.batteryPercentage": 0, "pd303_mc.backupIncreInfo.Energy3Info.devInfo.fullCap": 0,
            "pd303_mc.backupIncreInfo.Energy3Info.isConnect": 1, "ch1EnableSet": 1, "ch2EnableSet": 1, "ch3EnableSet": 0,
            # solar = high-voltage + low-voltage PV input; pvChargeWatts is not watts (reads 3 at any output)
            "pd303_mc.backupIncreInfo.Energy1Info.pvChargeWatts": 3, "pd303_mc.backupIncreInfo.Energy1Info.pvHeightChargeWatts": 117,
            "pd303_mc.backupIncreInfo.Energy1Info.pvLowChargeWatts": 0,
            "pd303_mc.backupIncreInfo.Energy2Info.pvChargeWatts": 3, "pd303_mc.backupIncreInfo.Energy2Info.pvHeightChargeWatts": 423,
            "pd303_mc.backupIncreInfo.Energy2Info.pvLowChargeWatts": 34,
            "wattInfo.gridWatt": 713.0, "wattInfo.allHallWatt": 713.0, "pd303_mc.masterIncreInfo.gridSta": 1,
            "foceChargeHight": 95, "loadInfo.hall1Watt": [231.6, 156.8],
            "pd303_mc.loadIncreInfo.hall1IncreInfo.ch1Info.chName": "Office/Bedroom 4",
        }
        s = server.summarize(raw)
        self.assertEqual([b["n"] for b in s["batteries"]], [1, 2])   # empty slot 3 skipped
        self.assertEqual((s["soc"], s["fullCapWh"], s["maxChargeSoc"], s["gridOnline"]), (12, 30720, 95, 1))
        self.assertEqual(s["circuits"][0]["name"], "Office/Bedroom 4")
        self.assertEqual(([b["solarWatt"] for b in s["batteries"]], s["solarWatt"]), ([117, 457], 574))


if __name__ == "__main__":
    unittest.main()
