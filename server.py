"""EcoFlow Smart Home Panel 2 dashboard + time-of-use grid-charge automation (rate plan: planner.load_plan).

Run:  python3 server.py   then open http://127.0.0.1:8787
Without ECOFLOW_ACCESS_KEY in .env it runs in demo mode with demo_quota.json.
Data (SQLite history + settings) lives in DATA_DIR (default ./data; /data in Docker).
Set DASHBOARD_PASSWORD (and optionally DASHBOARD_USER) to require a login; required unless HOST is 127.0.0.1.
"""
import base64
import hashlib
import hmac
import json
import os
import socket
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import Counter, deque
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from db import DB
from ecoflow_api import SSL_CTX, EcoFlow
import planner
from planner import afternoon_sun, charge_window, evening_target, balance, hold_battery, daily_solar_kwh, day_report, deadline_of, decide, hourly_kwh, next_window, offpeak_end, room_target, simulate, target_soc, hm12, fit_array_kw, fit_hourly_kw, solar_wh, solar_wh_hourly, tou_period

HERE = Path(__file__).parent
HISTORY_DAYS = 14
MIN_SAMPLES = 60  # ~1 hour of daylight polls before trusting the learned array size
POLL_S = 60
REREAD_S = 15  # after a command, read the panel again this soon so the dashboard shows the change
DPU_WH = 6144  # one DPU battery pack; fallback only if the panel omits backupFullCap

for line in (HERE / ".env").read_text().splitlines() if (HERE / ".env").exists() else []:
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

DATA_DIR = Path(os.environ.get("DATA_DIR", HERE / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
# Rate plan: RATE_PLAN (after .env, so it can be set there) or the one saved from Settings; else rates/pge-ev2a.json.
# Settings saves edits back to this same file, so there is one source either way.
PLAN_FILE = Path(os.environ.get("RATE_PLAN") or DATA_DIR / "rate_plan.json")
if os.environ.get("RATE_PLAN") or PLAN_FILE.exists():
    planner.use_plan(PLAN_FILE)
TZ = planner.PLAN["tz"]  # the plan's hours are local time where the meter is
CONFIG_FILE = DATA_DIR / "config.json"
db = DB(DATA_DIR / "homepower.db")
HOST = os.environ.get("HOST", "127.0.0.1")


def stamp(dt):
    return f"{dt:%b} {dt.day}, {hm12(dt)}"  # "Nov 6, 4:20 AM"

USER = os.environ.get("DASHBOARD_USER", "admin")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
# Control lease: only the copy holding it sends automatic commands. The referee copy (no LEADER_URL,
# normally the VPS) stores the lease; other copies ask it over HTTP. Latest start / "Take control" wins;
# if the holder stops renewing for LEASE_TTL s, a standby copy takes over.
INSTANCE = os.environ.get("INSTANCE_NAME") or socket.gethostname()
LEADER_URL = os.environ.get("LEADER_URL", "").rstrip("/")
LEADER_AUTH = "Basic " + base64.b64encode(
    f"{os.environ.get('LEADER_USER', 'admin')}:{os.environ.get('LEADER_PASSWORD', '')}".encode()).decode()
LEASE_TTL = 300

DEFAULTS = {
    "mode": "dry-run",           # off | dry-run | auto
    "min_soc": 60,               # battery % wanted by the deadline when the afternoon is sunny
    "min_soc_cloudy": 80,        # ...when little/no sun is forecast after the deadline (or no forecast)
    "sunny_after_wh": 300,       # forecast sunlight after the deadline (Wh/m2) that counts as "sunny"
    "lat": 0.0, "lon": 0.0,      # location for the weather forecast; 0,0 = no forecast
    "pv_kw": 0.0,                # fallback until history is learned: array kW DC; 0 = ignore solar
    "pv_pr": 0.8,                # fallback performance ratio (losses, tilt, shading)
    "capacity_wh": 0,            # 0 = panel-reported backupFullCap
    "charge_w": 0,               # 0 = use the panel's chargeWattPower setting
    "margin_min": 30,
    "charging_by_us": False,     # persisted so a restart can still turn off what we turned on
    # DPU balancing: pause one DPU so the house drains the other: keeps them within bal_max_spread %, and pauses
    # DPU 2 while DPU 1 is nearly full, so DPU 1 drains and makes room for its afternoon sun.
    "bal_mode": "dry-run",       # off | dry-run | auto, separate from the charging mode until verified on the panel
    "bal_full_soc": 90,          # pause DPU 2 when DPU 1 reaches this %
    "bal_release_soc": 75,       # resume DPU 2 when DPU 1 drops to this %
    "bal_sun_left_wh": 100,      # resume when less forecast sunlight than this (Wh/m2) is left today...
    "bal_dpu1_left_wh": 500,     # ...or, once DPU 1's own solar is learned, less than this much DPU 1 solar (Wh)
    "bal_max_spread": 10,        # pause the fuller DPU when the two are this many % apart
    "bal_paused": 0,             # DPU we paused, 0 = none (persisted, so we only ever resume what we paused)
    "bal_resume": 0,             # DPU we turned back on that the panel hasn't reported on yet, 0 = none
    # Discharge control: the panel's TOU mode keeps the house on grid off-peak (holds the battery); Self-powered
    # runs the house from the battery down to the backup reserve (releases it, making room for solar).
    "hold_mode": "dry-run",      # off | dry-run | auto
    "outage_reserve_soc": 20,    # % always kept for outages (the reserve when the battery is released)
    "reserve_held": None,        # reserve % an older version set to hold the battery; run_hold sets it back once
    "wind_gust_mph": 20,         # a forecast gust above this in the next 24 h counts as outage risk...
    "wind_reserve_soc": 60,      # ...and raises the outage reserve to this %
    "storm_mode": False,         # the user expects a storm: full batteries off-peak and no DPU paused, until turned off
    "wind_held": False,          # we raised the panel's reserves for wind (persisted, so we always set them back)
}
NUMERIC = {"outage_reserve_soc", "wind_gust_mph", "wind_reserve_soc", "bal_dpu1_left_wh", "bal_full_soc", "bal_release_soc", "bal_sun_left_wh", "bal_max_spread", "min_soc", "min_soc_cloudy", "sunny_after_wh", "lat", "lon", "pv_kw", "pv_pr", "capacity_wh", "charge_w", "margin_min"}

_saved = json.loads(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
cfg = {k: _saved.get(k, v) for k, v in DEFAULTS.items()}  # drops settings from older versions
if _saved.get("bal_held"):  # before 2026-11-13 only DPU 2 could be paused
    cfg["bal_paused"] = 2
lock = threading.Lock()
wake = threading.Event()  # set to start the next poll early
state = {"status": None, "decision": None, "error": None, "updated": None,
         "log": deque((f"{stamp(datetime.fromtimestamp(t, TZ))} {m}" for t, m in db.recent_events()), maxlen=50)}
weather = {"at": 0, "key": None, "data": None, "error": None}


def lease(force=False, peek=False):
    """Claim/renew control (or with peek, only look). Returns the holder's name, or None if
    nobody holds it / the referee is unreachable (= standby)."""
    if not LEADER_URL:
        return db.peek_lease(time.time(), LEASE_TTL) if peek else db.claim_lease(INSTANCE, time.time(), LEASE_TTL, force)
    req = urllib.request.Request(LEADER_URL + "/api/lease", method="POST",
                                 data=json.dumps({"holder": INSTANCE, "force": force, "peek": peek}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": LEADER_AUTH})
    try:
        with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as r:
            return json.load(r)["holder"]
    except Exception as e:  # can't confirm control -> never act (fail safe)
        state["leaseError"] = f"Can't reach control referee {LEADER_URL}: {type(e).__name__}: {e}"
        return None


def update_control(s, force=False):
    # Only a copy in Auto competes for control; Off/Dry-run copies just look, so they never
    # take control away from the copy that is actually automating.
    auto = cfg["mode"] == "auto"
    state["leaseError"] = None
    holder = lease(force=force) if auto else lease(peek=True)
    leader = auto and holder == INSTANCE
    if not auto:
        state.update(leader=False, holder=holder)
        return False
    if leader and not state.get("leader"):
        # Adopt the panel's current force-charge state, so we can turn off a charge the previous controller started.
        cfg["charging_by_us"] = any(b["forceCharge"] == "FORCE_CHARGE_ON" for b in s["batteries"] if b["enabled"] != 0)
        save_cfg()
        log(f"{INSTANCE} is now in control")
    elif not leader and state.get("leader", True):
        log(f"{INSTANCE} on standby: {holder or 'control referee unreachable'} is in control")
    state.update(leader=leader, holder=holder)
    return leader


def _rounded(x):
    return round(x, 3) if isinstance(x, float) else {k: _rounded(v) for k, v in x.items()} if isinstance(x, dict) else x


def day_data(day, now, cap_wh):
    """One local day: energy flow and money (planner.day_report), kWh per hour, solar per DPU."""
    start = datetime.combine(day, datetime.min.time(), TZ)
    span = (start.timestamp(), (start + timedelta(days=1)).timestamp())
    wh = db.battery_wh(*span)
    rows = [(datetime.fromtimestamp(ts, TZ), *rest, wh.get(ts)) for ts, *rest in db.readings_since(*span)]
    hours = hourly_kwh([(t, solar, load, grid) for t, _, load, grid, solar, *_ in rows])
    solar = daily_solar_kwh([(t, s1, s2) for t, _, _, _, _, s1, s2, _ in rows]).get(day.isoformat(), [0.0, 0.0])
    upto = now.hour + 1 if day == now.date() else 24
    return {"date": day.isoformat(), "readings": len(rows), "hourly": [[round(x, 3) for x in h] for h in hours[:upto]],
            "soc": [[t.hour * 60 + t.minute, round(soc)] for t, soc, *_ in rows if soc is not None],  # [minute of day, %]
            "solarDpu": [round(x, 2) for x in solar], "report": _rounded(day_report([(*r[:5], r[7]) for r in rows], cap_wh))}


def range_data(start, days):
    """Each local day in [start, start+days): kWh [solar, home, from grid] counted as in day_data, battery % [low, high, avg]."""
    t0 = datetime.combine(start, datetime.min.time(), TZ)
    by_day = {}
    for ts, soc, load, grid, solar, *_ in db.readings_since(t0.timestamp(), (t0 + timedelta(days=days)).timestamp()):
        t = datetime.fromtimestamp(ts, TZ)
        by_day.setdefault(t.date(), []).append((t, soc, solar, load, grid))
    out = []
    for k in range(days):
        d = start + timedelta(days=k)
        rows = by_day.get(d, [])
        hours = hourly_kwh([(t, solar, load, grid) for t, _, solar, load, grid in rows])
        socs = [r[1] for r in rows if r[1] is not None]
        out.append({"date": d.isoformat(), "readings": len(rows), "kwh": [round(sum(h[i] for h in hours), 2) for i in range(3)],
                    "soc": [round(min(socs)), round(max(socs)), round(sum(socs) / len(socs))] if socs else None})
    return out


def today_solar_kw(now, max_gap_s=300):
    """Measured solar so far today: {hour: average kW over the minutes with readings}.
    Hours with under 10 minutes of readings (app down, or the hour just started) are left out, not shown as 0."""
    start = datetime.combine(now.date(), datetime.min.time(), TZ)
    rows = [(datetime.fromtimestamp(ts, TZ), solar) for ts, _, _, _, solar, *_ in db.readings_since(start.timestamp(), now.timestamp() + 1)]
    ws, secs = [0.0] * 24, [0.0] * 24
    for (t, w), (t_next, _) in zip(rows, rows[1:]):
        dt = (t_next - t).total_seconds()
        if 0 < dt <= max_gap_s:
            ws[t.hour] += (w or 0) * dt
            secs[t.hour] += dt
    return {h: round(ws[h] / secs[h] / 1000, 2) for h in range(24) if secs[h] >= 600}


def refresh_savings(now, cap_wh):
    """Store today's totals (and any day this month not yet stored the new way) in daily_savings,
    then summarize today, this month and all time for the page."""
    today, month = now.date(), now.date().replace(day=1).isoformat()
    stored = {r[0]: r for r in db.daily_savings(month)}
    by_day = {}
    for d in range(1, today.day + 1):
        day = today.replace(day=d)
        if day != today and day.isoformat() in stored and stored[day.isoformat()][5] is not None:
            continue  # past day already stored with cost columns
        x = day_data(day, now, cap_wh)
        if x["readings"]:
            r = x["report"]
            by_day[day.isoformat()] = [r["saved"], r["home_kwh"], *x["solarDpu"], r["cost_without"], r["grid_cost"]]
    db.save_daily_savings(by_day, now.timestamp())
    hist = db.daily_savings()
    if not hist:
        return None
    t = next((h for h in hist if h[0] == today.isoformat()), None)
    m = [h for h in hist if h[0] >= month]
    add = lambda rows, i: round(sum(h[i] or 0 for h in rows), 2)
    return {"today": add([t] if t else [], 1), "todayWithout": add([t] if t else [], 5), "todayGrid": add([t] if t else [], 6),
            "total": add(m, 1), "monthWithout": add(m, 5), "monthGrid": add(m, 6),
            "allTime": add(hist, 1), "days": len(hist), "since": hist[0][0],
            "annual": round(add(hist, 1) / len(hist) * 365) if len(hist) >= 7 else None,  # needs a week of history
            "solarToday": [round(t[3] or 0, 2), round(t[4] or 0, 2)] if t else [0.0, 0.0]}


def dpu_profiles(now, max_soc, until_ts=2**62):
    """Per-DPU solar learned per hour of day from the last HISTORY_DAYS (see planner.fit_hourly_kw), readings before until_ts."""
    rows = [(datetime.fromtimestamp(ts, TZ).hour, s1, s2, c1, c2, g)
            for ts, s1, s2, c1, c2, g in db.dpu_samples(now.timestamp() - HISTORY_DAYS * 86400) if ts < until_ts]
    return (fit_hourly_kw([(h, s1, g, c1) for h, s1, _, c1, _, g in rows], max_soc),
            fit_hourly_kw([(h, s2, g, c2) for h, _, s2, _, c2, g in rows], max_soc))


def combined_profile(slots, p1, p2):
    """Whole-system solar kW per hour from the per-DPU profiles, for the DPUs actually connected.
    Only slots 1 and 2 are recorded, so with a third DPU its solar would be missing: use the combined fit then."""
    learned = {1: p1, 2: p2}
    if not slots or any(n not in learned for n in slots):
        return {}
    hours = set.intersection(*(set(learned[n]) for n in slots))  # hours every connected DPU has learned
    return {h: sum(learned[n][h] for n in slots) for h in hours}


def load_profile(now, min_n=20):
    """Usual home load (W) per hour of day over the last HISTORY_DAYS; hours with fewer readings are left out."""
    acc = {}
    for ts, _, load, *_ in db.readings_since(now.timestamp() - HISTORY_DAYS * 86400):
        if load is not None:
            a = acc.setdefault(datetime.fromtimestamp(ts, TZ).hour, [0.0, 0])
            a[0] += load; a[1] += 1
    return {h: a[0] / a[1] for h, a in acc.items() if a[1] >= min_n}


def simulate_held(now, until, s, hourly, p1, p2, profile, fallback_kw, cap, floor, max_soc, after=None):
    """simulate() for a held battery (house on grid, no load on it). Each DPU charges only from its own panels,
    paused or not (2026-12-07: DPU 1 at 90% had 0.9 kWh of room for 1.9 kWh of its sun, DPU 2 1.1 kWh for 0.1 kWh;
    pooled, no waste), so with learned per-DPU profiles each fills on its own; hours a DPU hasn't learned get its
    share of fallback_kw. soc is the capacity-weighted level of the enabled DPUs, the ones the panel's own level counts.
    after: (time, load_by_hour, load_now): the hold ends then and the enabled DPUs run the house, each its capacity share."""
    def run(soc, kw, fb, cap_b, share):
        end = min(until, after[0]) if after else until
        r = simulate(now, end, soc, hourly, kw, fb, {}, 0, cap_b, floor, max_soc)
        if end == until:
            return r
        loads, load_now = after[1], after[2]
        r2 = simulate(end, until, r["soc"], hourly, kw, fb, {h: w * share for h, w in loads.items()}, load_now * share,
                      cap_b, floor, max_soc)
        return {"soc": r2["soc"], **{k: r[k] + r2[k] for k in ("solar_wh", "home_wh", "wasted_wh")}}

    bats, own, total = s["batteries"], {1: p1, 2: p2}, sum(profile.values())
    if not (total > 0 and bats and all(b["n"] in own and b["fullCapWh"] for b in bats)):
        return run(s["soc"], profile, fallback_kw, cap, 1)
    on = [b for b in bats if b["enabled"]] or bats
    on_wh = sum(b["fullCapWh"] for b in on)
    runs = [(b, run(b["soc"], own[b["n"]], fallback_kw * sum(own[b["n"]].get(h, 0) for h in profile) / total,
                    b["fullCapWh"], b["fullCapWh"] / on_wh if b in on else 0)) for b in bats]
    counted = [(b, r) for b, r in runs if b in on]
    return {"soc": sum(b["fullCapWh"] * r["soc"] for b, r in counted) / sum(b["fullCapWh"] for b, _ in counted),
            **{k: sum(r[k] for _, r in runs) for k in ("solar_wh", "home_wh", "wasted_wh")}}


def learned_kw(now, max_soc):
    return fit_array_kw(db.solar_samples(now.timestamp() - HISTORY_DAYS * 86400), max_soc)

# strip: hosting dashboards (e.g. Coolify) pass pasted quotes/whitespace through literally -> "accessKey is invalid"
AK, SK, SN = (os.environ.get(k, "").strip().strip("'\"").strip() for k in ("ECOFLOW_ACCESS_KEY", "ECOFLOW_SECRET_KEY", "ECOFLOW_SN"))
DEMO = not (AK and SK)
# api-a (Americas), not the global api.ecoflow.com: that routes by caller location, so a VPS in Europe
# lands on the EU server, which rejects US keys with 8513 "accessKey is invalid".
api = None if DEMO else EcoFlow(AK, SK, os.environ.get("ECOFLOW_HOST") or "https://api-a.ecoflow.com")


def find_panel():
    """No ECOFLOW_SN set: use the account's Smart Home Panel 2 (serials start with HD31)."""
    devs = api.devices() or []
    panels = [d["sn"] for d in devs if d.get("sn", "").startswith("HD31")]
    if len(panels) != 1:
        raise RuntimeError(f"Found {len(panels)} Smart Home Panel 2 units in {[d.get('sn') for d in devs]}; set ECOFLOW_SN in .env")
    return panels[0]


def save_cfg():
    # Write a copy, then swap it in: a kill mid-write (redeploy) or two threads saving can't leave a broken file.
    tmp = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CONFIG_FILE)


def plan_source():
    """The current rate plan as written in its file (without the fields load_plan derives)."""
    return {k: v for k, v in planner.PLAN.items() if k not in planner.DERIVED}


def save_plan(plan):
    """Write a checked plan (load_plan's result) to PLAN_FILE and switch to it, time zone included."""
    global TZ
    tmp = PLAN_FILE.with_name(f"{PLAN_FILE.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({k: v for k, v in plan.items() if k not in planner.DERIVED}, indent=2))
    os.replace(tmp, PLAN_FILE)
    planner.PLAN, TZ = plan, plan["tz"]
    weather["key"] = None  # forecast hours are fetched in the plan's time zone


def log(msg):
    now = datetime.now(TZ)
    db.add_event(now.timestamp(), msg)
    state["log"].appendleft(f"{stamp(now)} {msg}")


def q(data, key, default=None):
    """Read a quota value; the API may return flat dotted keys, nested dicts, and/or a pd303_mc. prefix."""
    for k in (key, "pd303_mc." + key, key.removeprefix("pd303_mc.")):
        if k in data:
            return data[k]
        node = data
        for part in k.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if node is not None:
            return node
    return default


def summarize(d):
    bats = []
    for n in (1, 2, 3):
        soc = q(d, f"backupIncreInfo.Energy{n}Info.batteryPercentage")
        if soc is None or q(d, f"backupIncreInfo.Energy{n}Info.devInfo.fullCap") == 0:
            continue  # empty battery slot (the panel still reports isConnect=1 for it)
        watts = q(d, "wattInfo.chWatt", [])
        bats.append({"n": n, "soc": soc, "watt": watts[n - 1] if len(watts) >= n else None,
                     "fullCapWh": q(d, f"backupIncreInfo.Energy{n}Info.devInfo.fullCap"),
                     "temp": q(d, f"backupIncreInfo.Energy{n}Info.emsBatTemp"),
                     # high- plus low-voltage PV input (matches the DPU's own inHv/inLvMpptPwr);
                     # pvChargeWatts is not watts: it reads 3 whatever the output
                     "solarWatt": sum(q(d, f"backupIncreInfo.Energy{n}Info.pv{x}ChargeWatts") or 0 for x in ("Height", "Low")),
                     "enabled": q(d, f"ch{n}EnableSet"), "forceCharge": q(d, f"ch{n}ForceCharge")})
    hall = q(d, "loadInfo.hall1Watt", []) or []
    circuits = []
    for x in range(1, 13):
        name = q(d, f"loadIncreInfo.hall1IncreInfo.ch{x}Info.chName")
        if name is None and x > len(hall):
            continue
        circuits.append({"ch": x, "name": name or f"Circuit {x}",
                         "watt": hall[x - 1] if x <= len(hall) else None,
                         "on": q(d, f"loadIncreInfo.hall1IncreInfo.ch{x}Sta.loadSta")})
    return {
        "gridOnline": q(d, "masterIncreInfo.gridSta"), "gridVolt": q(d, "masterIncreInfo.gridVol"),
        "gridWatt": q(d, "wattInfo.gridWatt"), "loadWatt": q(d, "wattInfo.allHallWatt"),
        "soc": q(d, "backupIncreInfo.backupBatPer"), "fullCapWh": q(d, "backupIncreInfo.backupFullCap"),
        "remainWh": q(d, "backupIncreInfo.backupDischargeRmainBatCap"), "dischargeMin": q(d, "backupInfo.backupDischargeTime"),
        "backupReserveSoc": q(d, "backupReserveSoc"), "chargeWattPower": q(d, "chargeWattPower"),
        "maxChargeSoc": q(d, "foceChargeHight"), "epsMode": q(d, "epsModeInfo"),
        "stormGuard": q(d, "stormIsEnable"), "inStorm": q(d, "inStormMode"),
        "smartBackupMode": q(d, "smartBackupMode"), "batteries": bats, "circuits": circuits,
        "dischargeFloorSoc": q(d, "backupIncreInfo.curDischargeSoc"), "solarReserveSoc": q(d, "solarBackupReserveSoc"),
        "solarWatt": sum(b["solarWatt"] or 0 for b in bats),
        "reportedAt": q(d, "pd303_mc.uploadMark.time"),  # epoch s of the panel's last upload to EcoFlow's cloud
    }


def effective(s, now=None):
    c = {**cfg, **charge_window(now), "plan": planner.PLAN["name"]}
    c["capacity_wh"] = c["capacity_wh"] or s["fullCapWh"] or DPU_WH * max(1, len(s["batteries"]))
    c["charge_w"] = c["charge_w"] or s["chargeWattPower"] or 3000
    c["max_soc"] = s["maxChargeSoc"] or 100  # panel stops charging at its max level (target_soc caps to it)
    return c


def reread_soon():
    t = threading.Timer(REREAD_S, wake.set)
    t.daemon = True
    t.start()


def set_force_charge(s, on, now=None):
    params = {f"ch{b['n']}ForceCharge": "FORCE_CHARGE_ON" if on else "FORCE_CHARGE_OFF" for b in s["batteries"]
              if b["enabled"] != 0 or b["n"] in (cfg["bal_paused"], cfg["bal_resume"])}  # include a DPU only we paused
    if DEMO:
        for b in demo["batteries"]:
            b["forceCharge"] = params[f"ch{b['n']}ForceCharge"]
    else:
        api.set_shp2(SN, params)
    if not on:
        state["offAt"] = now or datetime.now(TZ)  # resend_off waits for a panel report newer than this
    reread_soon()
    log(f"Sent force charge {'ON' if on else 'OFF'}: {params}")


def set_reserve(s, pct):
    params = {"backupReserveSoc": int(pct)}
    if DEMO:
        demo["backupReserveSoc"] = params["backupReserveSoc"]
    else:
        api.set_shp2(SN, params)
    reread_soon()


def set_solar_reserve(pct):
    params = {"solarBackupReserveSoc": int(pct)}
    if DEMO:
        demo["solarReserveSoc"] = params["solarBackupReserveSoc"]
    else:
        api.set_shp2(SN, params)
    reread_soon()


TOU, SELF_POWERED = 1, 2  # the panel's smartBackupMode values (tested on the panel 2026-12-04)
MODE_NAME = {0: "no backup mode", TOU: "TOU", SELF_POWERED: "Self-powered", 3: "scheduled tasks"}


def set_panel_mode(n):
    params = {"smartBackupMode": n, "epsModeInfo": False}  # the panel can't be in EPS mode and a backup mode at once
    if DEMO:
        demo["smartBackupMode"] = n
    else:
        api.set_shp2(SN, params)
    reread_soon()


def run_hold(s, hold, why, leader, now, floor=None):
    """Hold the battery by putting the panel in TOU mode (it keeps the house on grid off-peak) and release it with
    Self-powered (the house runs from the battery down to the backup reserve, which makes room for solar).
    Only the copy in control on Auto sends; it resends at most every RESEND_S while the panel reports the other mode.
    Off, Dry-run or another copy in control leave the panel in whatever mode it's in."""
    floor = cfg["outage_reserve_soc"] if floor is None else floor
    if cfg["reserve_held"] is not None:  # a hold by backup reserve, from before holds used the panel's mode
        set_reserve(s, floor); log(f"Battery hold no longer uses the backup reserve: set it back to {floor:.0f}%")
        cfg["reserve_held"] = None
        save_cfg()
    want, last, had = TOU if hold else SELF_POWERED, state.get("modeSet"), s.get("smartBackupMode")
    if cfg["mode"] == "auto" and cfg["hold_mode"] == "auto" and leader:
        if had == want:
            return
        if last is None or last[1] != want:
            set_panel_mode(want)
            log(f"Battery {'held' if hold else 'released'}: panel set to {MODE_NAME[want]} mode ({why})")
        elif (now - last[0]).total_seconds() >= RESEND_S:
            set_panel_mode(want)
            log(f"Panel still in {MODE_NAME.get(had, had)} mode: sent {MODE_NAME[want]} again")
        else:
            return
        state["modeSet"] = (now, want)
    elif cfg["mode"] != "off" and cfg["hold_mode"] != "off":
        tag = "standby" if cfg["mode"] == "auto" and cfg["hold_mode"] == "auto" else "dry-run"
        msg = f"[{tag}] would {'hold the battery' if hold else 'let the battery run the house'}"
        if state.get("lastHold") != msg:
            log(f"{msg}: {why}")
        state["lastHold"] = msg


def set_dpu(n, enabled):
    # the panel takes 1 = on, 2 = off (0 is ignored) but reports an off DPU as 0 (tested on the panel 2026-12-04)
    params = {f"ch{n}EnableSet": 1 if enabled else 2}
    if DEMO:
        for b in demo["batteries"]:
            if b["n"] == n:
                b["enabled"] = 1 if enabled else 0
    else:
        api.set_shp2(SN, params)
    reread_soon()
    log(f"Sent DPU {n} {'resume' if enabled else 'pause'}: {params}")


def run_balance(s, c, now, hourly, leader, dpu1_profile):
    bats = {b["n"]: b for b in s["batteries"]}
    if 1 not in bats or 2 not in bats:
        return None
    last, rep = state.get("dpuSet"), s.get("reportedAt")  # no report time in demo data: treat it as fresh
    if cfg["bal_resume"] and bats[cfg["bal_resume"]]["enabled"] and (last is None or rep is None or rep > last.timestamp()):
        cfg["bal_resume"] = 0  # the panel took it
        save_cfg()
    off = [n for n in (1, 2) if bats[n]["enabled"] == 0 and n not in (cfg["bal_paused"], cfg["bal_resume"])]
    if off:
        return {"hold": 0, "held": cfg["bal_paused"], "mode": cfg["bal_mode"],
                "why": f"DPU {off[0]} is disabled in the EcoFlow app; leaving both alone"}
    eod = now.replace(hour=23, minute=59)
    sun_hours = {(t - timedelta(hours=1)).hour for t, g in hourly if g and now < t and t - timedelta(hours=1) <= eod}
    # DPU 1's own expected solar (Wh), but only once its profile covers every daylight hour left:
    # unlearned hours would count as zero sun and release DPU 2 by mistake.
    if dpu1_profile and hourly and sun_hours <= dpu1_profile.keys():
        sun_left, sun_min = solar_wh_hourly(now, eod, hourly, dpu1_profile, 0), cfg["bal_dpu1_left_wh"]
    else:                        # until learned: sunlight left today (Wh/m2)
        sun_left, sun_min = (solar_wh(now, eod, hourly, 1, 1) if hourly else None), cfg["bal_sun_left_wh"]
    grid_charging = cfg["charging_by_us"] or any(b["forceCharge"] == "FORCE_CHARGE_ON" for b in bats.values())
    hold, why = balance(bats[1]["soc"], bats[2]["soc"], bool(s["gridOnline"]), grid_charging, sun_left, sun_min,
                        cfg["bal_paused"], c)
    if hold != cfg["bal_paused"] and cfg["bal_mode"] != "off":
        if cfg["bal_mode"] == "auto" and leader:
            if cfg["bal_paused"]:  # resume first: never both paused
                set_dpu(cfg["bal_paused"], True)
                cfg["bal_resume"], cfg["bal_paused"] = cfg["bal_paused"], 0
                save_cfg()
                state["dpuSet"] = now
                log(why)
            back = cfg["bal_resume"]
            if hold and (back in (0, hold) or bats[back]["enabled"]):  # else wait until the other one is back on
                set_dpu(hold, False)
                cfg["bal_paused"] = hold
                if back == hold:
                    cfg["bal_resume"] = 0
                save_cfg()
                state["dpuSet"] = now
                log(why)
        else:
            act = f"pause DPU {hold}" if hold else f"resume DPU {cfg['bal_paused']}"
            msg = f"[{'standby' if cfg['bal_mode'] == 'auto' else 'dry-run'}] would {act}"
            if state.get("lastBal") != msg:
                log(f"{msg}: {why}")
            state["lastBal"] = msg
    else:
        state["lastBal"] = None
        if (hold and bats[hold]["enabled"] and cfg["bal_mode"] == "auto" and leader
                and (last is None or (now - last).total_seconds() >= RESEND_S)):
            set_dpu(hold, False)
            log(f"DPU {hold} still on: sent the pause again")
            state["dpuSet"] = now
    back, last = cfg["bal_resume"], state.get("dpuSet")
    if (back and not bats[back]["enabled"] and cfg["bal_mode"] == "auto" and leader
            and (last is None or (now - last).total_seconds() >= RESEND_S)):
        set_dpu(back, True)
        log(f"DPU {back} still off: sent the resume again")
        state["dpuSet"] = now
    return {"hold": hold, "held": cfg["bal_paused"], "mode": cfg["bal_mode"], "why": why}


def note_battery_use(s, now):
    """Log when the panel switches the house between grid and battery (it decides that itself).
    Battery supply = home load - grid draw; >150 W is on battery, <50 W on grid, in between keeps the last state."""
    supply = (s["loadWatt"] or 0) - (s["gridWatt"] or 0)
    was = state.get("onBattery")
    now_on = True if supply > 150 else False if supply < 50 else was
    state["onBattery"] = now_on
    if was is None or now_on is None or now_on == was:
        return  # first reading after a start, or no change
    extra = f"battery {s['soc']:.0f}%, panel floor {s.get('dischargeFloorSoc') or 0:.0f}%, solar reserve {s.get('solarReserveSoc') or 0:.0f}%"
    log(f"Battery took over the house at {hm12(now)} ({supply:.0f} W; {extra})" if now_on
        else f"House back on grid at {hm12(now)} ({extra})")


FORCE_MIN_S = 900   # least time between our own force charge ON and OFF
RESEND_S = 300      # how often to repeat an OFF the panel hasn't taken


def resend_off(s, now, leader):
    """The panel sometimes keeps force charging after our OFF (2026-11-15/16: 8.6 kW until 95%, into peak).
    In Auto, the copy in control sends OFF again while the panel still reports force charge ON.
    The panel may upload only every 15 min, so only a report made after our last OFF counts."""
    stuck = [b["n"] for b in s["batteries"]
             if b["forceCharge"] == "FORCE_CHARGE_ON" and (b["enabled"] != 0 or b["n"] in (cfg["bal_paused"], cfg["bal_resume"]))]
    off, rep = state.get("offAt"), s.get("reportedAt")  # no report time in demo data: treat it as fresh
    if (stuck and leader and not cfg["charging_by_us"]  # leader: only ever a copy in Auto
            and (off is None or ((rep is None or rep > off.timestamp()) and (now - off).total_seconds() >= RESEND_S))):
        set_force_charge(s, False, now)
        log(f"Panel still force charging DPU {', '.join(map(str, stuck))} after our OFF: sent OFF again")


SOLAR_RESET_S = 900  # the panel may report only every 15 min: don't resend before it has shown the last write


def note_grid_charge(s, now, ours, leader=False, floor=None):
    """Warn when the battery charges from the grid without our force charge (2026-11-09: the panel topped
    up to its own 95% solar reserve after we turned force charge off, and the afternoon sun was wasted).
    Grid into battery = grid draw beyond the house; >500 W starts, <100 W ends. The panel runs the house from the
    grid first and sends solar to the battery in either mode, so grid covering the house isn't a charge
    (2026-12-07 in TOU and 2026-12-09 in Self-powered: read as one, it reset the solar reserve every 15 min)."""
    into = (s["gridWatt"] or 0) - (s["loadWatt"] or 0)
    was, floor = state.get("unplannedCharge"), cfg["outage_reserve_soc"] if floor is None else floor
    on = not ours and bool(s["gridOnline"]) and (into > 500 or (was is not None and into >= 100))
    # While wind holds the reserves up, the panel grid-charging to the wind reserve is the plan, not a fault.
    if on and was is None and not (cfg["wind_held"] and s["soc"] < floor and tou_period(now)[0] == "off-peak"):
        state["unplannedCharge"] = now
        br, sr = s.get("backupReserveSoc") or 0, s.get("solarReserveSoc") or 0
        # 2026-11-18: 93% -> 97% past the 95% max with both reserves far below and Storm Guard on (gusts forecast)
        hint = ("Storm Guard is on and the reserves don't explain it: Storm Guard charges to full for a forecast storm, "
                "past the max charge level. Turn it off in the EcoFlow app to stop this"
                if s.get("stormGuard") and s["soc"] >= max(br, sr) else
                "Check the panel's reserve and backup-mode settings in the EcoFlow app")
        log(f"Warning: the panel is charging the battery from the grid without our force charge ({into:.0f} W; battery "
            f"{s['soc']:.0f}%, backup reserve {br:.0f}%, solar reserve {sr:.0f}%). {hint}")
    elif not on and was is not None:
        state["unplannedCharge"] = None
        mx = s.get("maxChargeSoc")
        over = f", above the {mx:.0f}% max charge level" if mx and s["soc"] > mx else ""
        log(f"Unplanned grid charge ended at {hm12(now)} (started {hm12(was)}, battery {s['soc']:.0f}%{over})")
    # The panel grid-charges up to its own solar reserve, which it raises by itself (95% on 2026-11-13): set it back
    # to the outage reserve. It may raise it again (22% -> 20% -> 22% within 9 min on 2026-11-14), so recheck.
    sr, last = s.get("solarReserveSoc"), state.get("solarReset")
    if (on and leader and cfg["mode"] == "auto" and sr is not None and sr > floor
            and (last is None or (now - last).total_seconds() >= SOLAR_RESET_S)):
        set_solar_reserve(floor)
        state["solarReset"] = now
        log(f"Set the panel's solar reserve {sr:.0f}% -> {floor:.0f}% to stop the unplanned grid charge")


PANEL_MAX_RESERVE = 50  # backupReserveSoc 60 read back as 50 twice on 2026-11-18: the panel's limit


def outage_floor(now, w, max_soc=100):
    """The outage reserve: the panel's max charge level in storm mode, else the wind reserve while a gust above
    the limit is forecast in the next 24 h."""
    if cfg["storm_mode"]:
        return max_soc, "storm mode is on"
    peak = max((g for t, g in (w or {}).get("gusts", []) if g is not None and now < t <= now + timedelta(hours=24)), default=0)
    if peak > cfg["wind_gust_mph"]:
        return max(cfg["outage_reserve_soc"], cfg["wind_reserve_soc"]), f"gusts to {peak:.0f} mph forecast in the next 24 h"
    return cfg["outage_reserve_soc"], None


def wind_skipped(s, floor, wind, now):
    """Gusts forecast at part-peak or peak with the battery below the wind backup reserve: holding it would make the
    panel charge from the grid at that price (2026-12-23), so the outage reserve applies instead."""
    return bool(wind) and tou_period(now)[0] != "off-peak" and s["soc"] < min(floor, PANEL_MAX_RESERVE)


def run_wind(s, floor, wind, now, leader, known):
    """Wind: raise the panel's backup reserve (the house stops using the battery there; max 50%) and solar reserve
    (the panel grid-charges up to it) to the wind reserve. Calm: set both back to the outage reserve, once.
    Only the copy in control on Auto raises; any copy sets back what it raised, but only
    on a known calm forecast: with none loaded yet (restart during an Open-Meteo outage) it keeps them."""
    backup, last = min(floor, PANEL_MAX_RESERVE), state.get("windSet")
    # At a high price the panel must not grid-charge for wind (2026-12-23: raised to 50%/60% at 6 and 7 PM with the
    # battery at 35-39%, it bought 4.8 kWh at peak and the house ran on grid until 9 PM). So then the solar reserve
    # goes no higher than the backup reserve, neither is raised while the battery is below it, and an earlier raise
    # is set back then (see wind_skipped).
    period = tou_period(now)[0]
    expensive, out = period != "off-peak", cfg["outage_reserve_soc"]
    solar = backup if expensive else floor
    # a new price period doesn't wait: storm mode turned on at 2:55 PM would grid-charge at 8.7 kW until 3:10
    resend = last is None or tou_period(last)[0] != period or (now - last).total_seconds() >= SOLAR_RESET_S
    if wind and leader and cfg["mode"] == "auto":
        br, sr = s.get("backupReserveSoc") or 0, s.get("solarReserveSoc") or 0
        if wind_skipped(s, floor, wind, now):
            # a raise from before the price went up (2:50 PM: still charging at 3 PM) is set back too
            if cfg["wind_held"] and max(br, sr) > out and resend:
                if br > out:
                    set_reserve(s, out)
                if sr > out:
                    set_solar_reserve(out)
                state["windSet"], state["windSkip"] = now, True
                log(f"Wind: set the panel's backup and solar reserves back to {out:.0f}% at {period} price: the battery "
                    f"({s['soc']:.0f}%) is below {backup:.0f}%, so the panel would charge it from the grid ({wind})")
            elif not state.get("windSkip"):
                state["windSkip"] = True
                log(f"Wind: not raising the reserves at {period} price: the battery ({s['soc']:.0f}%) is below "
                    f"{backup:.0f}%, so the panel would charge it from the grid ({wind})")
            return
        low_b, low_s = br < backup, sr < solar
        storm_over = cfg["wind_held"] == "storm" and not cfg["storm_mode"]  # still windy: back down to the wind reserve
        high_s = (expensive or storm_over) and cfg["wind_held"] and sr > solar
        if (low_b or low_s or high_s) and resend:
            if low_b:
                set_reserve(s, backup)
            if low_s or high_s:
                set_solar_reserve(solar)
            state["windSet"] = now
            cfg["wind_held"] = "storm" if cfg["storm_mode"] else True
            save_cfg()
            log(f"Wind: set the panel's backup reserve to {max(br, backup):.0f}% and solar reserve to {solar:.0f}% ({wind})")
    if not wind:
        state["windSkip"] = False
    # Out of Auto nothing would lower them at 3 PM, and the panel would grid-charge up to them at peak price.
    if cfg["wind_held"] and (cfg["mode"] != "auto" or (not wind and known)):
        set_reserve(s, out)
        if (s.get("solarReserveSoc") or 0) > out:
            set_solar_reserve(out)
        over = "Mode is no longer Auto" if cfg["mode"] != "auto" else "Storm mode is off" if cfg["wind_held"] == "storm" else "Wind has passed"
        state["windSet"] = None
        cfg["wind_held"] = False
        save_cfg()
        log(f"{over}: set the panel's backup and solar reserves back to {out:.0f}%")
        state["windBack"] = now
    back = state.get("windBack")
    # 2026-12-09: the backup reserve stayed at 50% after a windstorm; the panel can ignore the write setting it back
    if back and not wind and (now - back).total_seconds() >= SOLAR_RESET_S:
        state["windBack"] = None
        br = s.get("backupReserveSoc") or 0
        if br > floor:
            log(f"Warning: the panel's backup reserve is still {br:.0f}% after the wind passed (we set it back to "
                f"{floor:.0f}%), so the house goes on grid there. Set it to {floor:.0f}% in the EcoFlow app")


def manual_force(on, now=None):
    """Force charge button: sends it once. The plan stays in control: in Auto, the next poll sets it back to
    whatever the plan wants (so on/off by hand is for testing, not an override)."""
    if state["status"] is None:
        raise ValueError("no panel data yet")
    with lock:
        set_force_charge(state["status"], on, now)
        cfg["charging_by_us"] = on  # what's on the panel now, so the plan compares against reality
        save_cfg()


demo = None


def fetch():
    global demo
    if DEMO:
        if demo is None:
            demo = summarize(json.loads((HERE / "demo_quota.json").read_text()))
        return demo, {"demo": True}
    global SN
    SN = SN or find_panel()
    raw = api.quota_all(SN)
    return summarize(raw), raw


def get_weather():
    """Hourly irradiance + cloud cover from Open-Meteo (free, no key), cached 30 min."""
    key = (cfg["lat"], cfg["lon"])
    if key == (0, 0):
        return None
    if weather["key"] != key or time.time() - weather["at"] > 1800:
        url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
            "latitude": cfg["lat"], "longitude": cfg["lon"], "timezone": TZ.key,
            "past_days": 1, "forecast_days": 2,  # past hours come back as Open-Meteo's after-the-fact estimate
            "hourly": "shortwave_radiation,direct_radiation,diffuse_radiation,cloud_cover,temperature_2m,wind_gusts_10m",
            "wind_speed_unit": "mph",
            "daily": "sunrise,sunset"})
        try:
            with urllib.request.urlopen(url, timeout=20, context=SSL_CTX) as r:
                d = json.load(r)
            h = d["hourly"]
            times = [datetime.fromisoformat(t).replace(tzinfo=TZ) for t in h["time"]]
            db.save_weather(list(zip((t.timestamp() for t in times), h["shortwave_radiation"], h["direct_radiation"],
                                     h["diffuse_radiation"], h["cloud_cover"], h["temperature_2m"])), time.time())
            today = datetime.now(TZ).date().isoformat()
            i = d["daily"]["time"].index(today) if today in d["daily"]["time"] else 0
            weather.update(at=time.time(), key=key, error=None, data={
                "hourly": list(zip(times, h["shortwave_radiation"], h["cloud_cover"])),
                "gusts": list(zip(times, h["wind_gusts_10m"])),
                "sunrise": d["daily"]["sunrise"][i][11:], "sunset": d["daily"]["sunset"][i][11:]})
        except Exception as e:  # keep the last forecast; with none, solar counts as 0 (charges more, never less)
            weather.update(at=time.time(), error=f"Weather: {type(e).__name__}: {e}")
    return weather["data"]


PANEL_STALE_S = 1200  # panel uploads every 9-12 s on 2026-11-06, but only every 15 min on 2026-11-13: 15 min plus slack


class PanelStale(RuntimeError):
    """Shown on the dashboard as-is: a plain warning, not a crash."""


def tick(now=None):
    s, raw = fetch()
    if s["soc"] is None:  # never act on missing data (a 0% default would trigger charging)
        raise RuntimeError("battery level (backupIncreInfo.backupBatPer) missing from panel data")
    now = now or datetime.now(TZ)
    rep = s.get("reportedAt")
    if rep and now.timestamp() - rep > PANEL_STALE_S:
        # EcoFlow keeps serving the last snapshot when the panel stops uploading: never act on or record it
        t = datetime.fromtimestamp(rep, TZ)
        raise PanelStale(f"Panel data is frozen: the Smart Home Panel last reported to EcoFlow at {t:%-I:%M %p} "
                           f"({int((now.timestamp() - rep) // 60)} min ago). The numbers shown are from then, and automation "
                           "is paused until it reports again. Check the panel and both DELTA Pro Ultras in the EcoFlow app.")
    w = get_weather()
    leader = update_control(s)
    with lock:
        c = effective(s, now)
        deadline = deadline_of(now, c)
        hourly = [(t, ghi or 0) for t, ghi, _ in w["hourly"]] if w else []
        ghi_now = next((g for t, g in hourly if t - timedelta(hours=1) <= now < t), 0)
        b = {x["n"]: x for x in s["batteries"]}
        db.add_reading(now.timestamp(), s["soc"], s["solarWatt"], s["loadWatt"], s["gridWatt"], ghi_now, cfg["charging_by_us"],
                       *(b.get(n, {}).get("solarWatt") for n in (1, 2)), *(b.get(n, {}).get("soc") for n in (1, 2)),
                       s.get("remainWh"))
        fit_kw, fit_n = learned_kw(now, c["max_soc"])
        if fit_n >= MIN_SAMPLES:
            c["pv_kw"], c["pv_pr"], c["pv_source"] = round(fit_kw, 2), 1.0, f"learned from {fit_n} readings"
        else:
            c["pv_source"] = f"manual setting (learning: {fit_n}/{MIN_SAMPLES} readings)"
        c["sun_after_wh"] = afternoon_sun(now, c, hourly)
        c["min_soc"], c["target_why"] = target_soc(c, c["sun_after_wh"])
        p1, p2 = dpu_profiles(now, c["max_soc"])
        profile = combined_profile(b, p1, p2)
        fallback_kw = c["pv_kw"] * c["pv_pr"]
        c["profile_hours"] = [len(p1), len(p2)]
        if profile:
            c["pv_source"] += f"; per-DPU hourly profile for {len(profile)} h"
        pv_wh = solar_wh_hourly(now, deadline, hourly, profile, fallback_kw)
        # The panel runs the house from the battery at any hour (down to its backup reserve), so simulate that
        # instead of assuming all solar is stored; and leave room at the deadline for the afternoon's spare sun.
        loads, load_now = load_profile(now), s["loadWatt"] or 0
        wind_floor, wind = outage_floor(now, w, c["max_soc"])  # the panel's own reserve moves while we hold the battery
        floor = cfg["outage_reserve_soc"] if wind_skipped(s, wind_floor, wind, now) else wind_floor
        model = (hourly, profile, fallback_kw, loads, load_now, c["capacity_wh"], floor, c["max_soc"])
        if loads:  # without a learned load the fixed target stays (one live reading is too noisy for the evening)
            want = c["min_soc"]
            until = next_window(deadline)
            c["min_soc"], need = evening_target(want, deadline, *model, until=until)
            if c["min_soc"] < want:
                c["target_why"] += f"; lowered to the evening's need ({need:.0f}% until {'midnight' if until.hour == until.minute == 0 else hm12(until)})"
        want = c["min_soc"]
        c["min_soc"], room = room_target(want, deadline, *model)
        if room and c["min_soc"] < want:
            c["target_why"] += f"; lowered so {room:.0f}% of afternoon sun fits"
        period, season, price = tou_period(now)
        held = (s, hourly, p1, p2, profile, fallback_kw, c["capacity_wh"], floor, c["max_soc"])
        held_sim = simulate_held(now, deadline, *held)
        # Waste over the whole day, not only until the hold ends: a battery held full by 3 PM loses the afternoon's
        # sun (2026-12-05..07: ~2 kWh a sunny day from a 53-59% start), so the house uses it off-peak to make room.
        # Off-peak outside the cheap window (SDG&E weekdays 10 AM-2 PM), the hold ends with these hours.
        hold_end = deadline if c["open"] else offpeak_end(now)
        day_end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        day = (now, max(day_end, hold_end))
        held_waste = simulate_held(*day, *held, after=(hold_end, loads, load_now))["wasted_wh"]
        # re-hold only with 3% to spare (~0.5 kWh of DPU 1), so a small forecast change doesn't flip the hold
        margin_waste = simulate_held(*day, *held[:-1], c["max_soc"] - 3, after=(hold_end, loads, load_now))["wasted_wh"]
        # the forecast can miss the sun: a held DPU already full in daylight is wasting it now
        daylight = bool(w) and w["sunrise"] <= f"{now:%H:%M}" < w["sunset"]  # not the forecast: it's what can be wrong
        full_in_sun = daylight and any(x["enabled"] and x["soc"] >= c["max_soc"] - 1 for x in s["batteries"])
        hold, hold_why = hold_battery(period, bool(s["gridOnline"]), held_waste / 1000, s.get("smartBackupMode") == TOU,
                                      margin_waste / 1000, full_in_sun)
        storm = cfg["storm_mode"] and bool(s["gridOnline"]) and period == "off-peak"
        if storm:  # a full battery matters more than solar it can't store or a TOU charge
            hold, hold_why = True, "storm mode: the battery is kept full in case of an outage"
        elif hold and state.get("touCharged") == now.date():
            hold, hold_why = False, "the panel's TOU schedule grid-charged the battery today, so it isn't held in TOU mode again until tomorrow"
        held_now = hold and cfg["hold_mode"] == "auto"  # only plan on a hold we actually send
        sim = held_sim if held_now else simulate(now, deadline, s["soc"], *model)  # held: house on grid until the deadline
        c["load_hours"] = len(loads)
        d = decide(now, s["soc"], c, pv_wh, cfg["charging_by_us"], projected=round(sim["soc"], 1))
        if s["gridOnline"] == 0:  # outage: the panel runs the house from the battery; there's nothing to charge from
            d = {**d, "kind": "outage", "charge": False, "start_at": None,
                 "reason": "Grid is down: the battery is powering the house; no grid charging until it returns"}
        charge, reason, start_at = d["charge"], d["reason"], d["start_at"]
        mode = cfg["mode"]
        # Once the cheap window is over, a copy always stops a charge it started, even on standby:
        # no copy ever wants grid charging then, so this can't fight the copy in control.
        own_stop = not charge and cfg["charging_by_us"] and d["kind"] == "outside"
        # The panel charges at ~8.7 kW, not the planned 4 kW, so the 2% stop buffer filled in 5 min and the plan
        # flipped on/off every half hour (2026-11-16); the panel then ignored one OFF. Keep each switch 15 min.
        last = state.get("forceSwitch")  # (time, on) of our last automatic switch
        hold_switch = (last is not None and last[1] != charge and (now - last[0]).total_seconds() < FORCE_MIN_S
                       and d["kind"] not in ("outside", "outage"))
        if mode != "off" and charge != cfg["charging_by_us"]:
            if mode == "auto" and leader and hold_switch:  # a standby copy logs "would" below instead
                msg = f"Keeping force charge {'OFF' if charge else 'ON'} until {hm12(last[0] + timedelta(seconds=FORCE_MIN_S))} (at least 15 min between switches)"
                if state.get("lastWould") != msg:
                    log(f"{msg}: {reason}")
                state["lastWould"] = msg
            elif mode == "auto" and (leader or own_stop):
                set_force_charge(s, charge, now)
                cfg["charging_by_us"] = charge
                # an outage or the window's end isn't the plan changing its mind: don't make the next switch wait
                state["forceSwitch"] = None if d["kind"] in ("outside", "outage") else (now, charge)
                save_cfg()
            else:
                msg = f"[{'standby' if mode == 'auto' else 'dry-run'}] would turn force charge {'ON' if charge else 'OFF'}"
                if state.get("lastWould") != msg:  # log once per change, not every minute
                    log(f"{msg}: {reason}")
                state["lastWould"] = msg
        else:
            state["lastWould"] = None
        # Safety first: a failing write below (reserve, wind, DPU pause) must not skip the OFF resend.
        note_grid_charge(s, now, cfg["charging_by_us"], leader, floor)
        # 2026-12-08: TOU mode follows the app's own schedule, which grid-charged both DPUs at 4 kW during a hold
        if hold and not storm and s.get("smartBackupMode") == TOU and state.get("unplannedCharge"):
            state["touCharged"] = now.date()
            hold, hold_why = False, "the panel's TOU schedule is charging the battery from the grid"
        resend_off(s, now, leader)
        run_hold(s, hold, hold_why, leader, now, floor)
        run_wind(s, wind_floor, wind, now, leader, w is not None or (cfg["lat"], cfg["lon"]) == (0, 0))  # no location: rule off
        bal = run_balance(s, c, now, hourly, leader, p1)
        note_battery_use(s, now)
        saved = refresh_savings(now, c["capacity_wh"])
        state["cap_wh"] = c["capacity_wh"]
        # Open-Meteo values are the mean of the hour ending at t, so label each bar with the hour it covers.
        # Past hours: expected output from what was learned before today, so the measured bar isn't compared with itself.
        actual = today_solar_kw(now)
        b1, b2 = dpu_profiles(now, c["max_soc"], datetime.combine(now.date(), datetime.min.time(), TZ).timestamp())
        before = {h: b1[h] + b2[h] for h in b1.keys() & b2.keys()}
        forecast = []
        for t, ghi, cc in (w["hourly"] if w else []):
            h = t - timedelta(hours=1)
            # every hour that overlaps daylight: Open-Meteo often gives 0 for the last hour before sunset
            daylight = w["sunrise"] < f"{h + timedelta(hours=1):%H:%M}" and f"{h:%H:%M}" < w["sunset"]
            if h.date() == now.date() and ((ghi or 0) > 0 or daylight):
                ghi = ghi or 0
                kw = (before if h.hour < now.hour else profile).get(h.hour, fallback_kw)
                forecast.append({"hour": f"{h:%H}", "cloud": cc, "ghi": round(ghi), "kw": round(ghi / 1000 * kw, 2), "actual": actual.get(h.hour)})
        state.update(status=s, raw=raw, error=weather["error"], updated=now.isoformat(timespec="seconds"), decision={
            "charge": charge, "kind": d["kind"], "reason": reason, "startAt": start_at and start_at.strftime("%H:%M"),
            "doneAt": d.get("done_at") and d["done_at"].strftime("%H:%M"),
            "projectedSoc": d["projected_soc"], "solarKwh": round(pv_wh / 1000, 1),
            "homeKwh": round(sim["home_wh"] / 1000, 1), "wastedKwh": round(sim["wasted_wh"] / 1000, 1),
            "sunrise": w and w["sunrise"], "sunset": w and w["sunset"], "forecast": forecast,
            "period": period, "season": season, "price": price, "effective": c,
            "battery": {"hold": hold, "why": hold_why, "panelMode": MODE_NAME.get(s.get("smartBackupMode")), "floor": floor, "wind": wind, "mode": cfg["hold_mode"]},
        }, savings=saved, balance=bal, control={"instance": INSTANCE, "holder": state.get("holder"), "leader": leader,
                    "referee": LEADER_URL or "this copy", "error": state.get("leaseError")})


def loop():
    failed = None  # current stretch of failed polls: (start time, Counter of reasons)
    while True:
        wake.clear()
        try:
            tick()
            if failed:  # a failed poll records no reading, so say how long the history has a hole
                why = ", ".join(f"{k} ×{v}" for k, v in failed[1].items())
                log(f"Polling recovered: {sum(failed[1].values())} polls failed since {failed[0]:%-I:%M %p} ({why})")
                failed = None
        except Exception as e:  # keep polling; show the error on the dashboard
            state["error"] = str(e) if isinstance(e, PanelStale) else f"{type(e).__name__}: {e}"
            if not isinstance(e, PanelStale):  # expected while the panel is offline: no traceback every minute
                traceback.print_exc()
            if not failed:
                failed = (datetime.now(TZ), Counter())
                log(f"Poll failed (readings may have a gap until it recovers): {state['error'][:200]}")
            failed[1]["panel not reporting" if isinstance(e, PanelStale) else type(e).__name__] += 1
        wake.wait(POLL_S)


SESSION_DAYS = 365  # iPhone home-screen apps don't keep basic-auth logins, so the page signs in with a cookie


def _session_sig(exp):
    # Keyed by the password: changing DASHBOARD_PASSWORD signs out every device.
    return hmac.new(PASSWORD.encode(), f"{USER}|{exp}".encode(), hashlib.sha256).hexdigest()


def make_session(now=None):
    exp = int((now or time.time()) + SESSION_DAYS * 86400)
    return f"{exp}.{_session_sig(exp)}"


def valid_session(cookie_header, now=None):
    try:
        exp, _, sig = SimpleCookie(cookie_header)["hp_session"].value.partition(".")
        return int(exp) > (now or time.time()) and hmac.compare_digest(sig, _session_sig(int(exp)))
    except Exception:
        return False


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="theme-color" content="#0f172a">
<title>Home Power · Sign in</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f172a;color:#f8fafc;font:16px/1.5 system-ui,-apple-system,sans-serif;padding:16px}
form{width:100%;max-width:340px;display:grid;gap:12px;background:#1b2336;border:1px solid #2b3549;border-radius:16px;padding:24px}
h1{font-size:20px;margin:0 0 4px}label{display:grid;gap:4px;font-size:14px;color:#94a3b8}
input{font:inherit;min-height:44px;padding:8px 10px;border:1px solid #475569;border-radius:10px;background:#0f172a;color:#f8fafc}
button{font:inherit;font-weight:600;min-height:44px;border:0;border-radius:10px;background:#22c55e;color:#0f172a;cursor:pointer}
.err{color:#f87171;font-size:14px;margin:0}</style></head><body>
<form method="post" action="/login"><h1>Home Power</h1>{error}
<label>Username<input name="user" autocomplete="username" autocapitalize="none" required></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button>Sign in</button></form></body></html>"""


NO_PASSWORD = "Set DASHBOARD_PASSWORD to use this through a proxy or another device, then restart the app."
AUTH_FAIL = threading.Lock()


def slow_fail():
    """Wait 1 s after a wrong password, one at a time: parallel connections can't guess faster."""
    with AUTH_FAIL:
        time.sleep(1)


def matches(user, pw):
    """compare_digest on bytes: on str it raises TypeError for non-ASCII (a password with "ä" could never sign in)."""
    return hmac.compare_digest(user.encode(), USER.encode()) & hmac.compare_digest(pw.encode(), PASSWORD.encode())


def authorized(header, cookie="", proxied=False):
    if not PASSWORD:
        # Only allowed on localhost (checked at startup). A reverse proxy on the same machine also arrives from
        # 127.0.0.1, but adds X-Forwarded-For: that's the internet, so refuse it.
        return not proxied
    if valid_session(cookie):
        return True
    try:
        user, _, pw = base64.b64decode(header.removeprefix("Basic ")).decode().partition(":")
    except Exception:
        return False
    if matches(user, pw):
        return True
    if header.startswith("Basic "):  # a wrong guess (no header at all is just a first visit)
        slow_fail()
    return False


def to_json(obj):
    return json.dumps(obj, default=lambda o: o.isoformat() if isinstance(o, date) else list(o)).encode()  # deque, date, datetime


class Handler(BaseHTTPRequestHandler):
    def _signed_in(self):
        h = self.headers
        # Proxies name the client in one of these; a bare nginx proxy_pass adds none, hence the README's password rule.
        proxied = any(k in h for k in ("X-Forwarded-For", "Forwarded", "X-Real-IP"))
        return authorized(h.get("Authorization", ""), h.get("Cookie", ""), proxied)

    def _auth(self):
        if self._signed_in():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Home Power", charset="UTF-8"')
        self.end_headers()
        return False

    def _json(self, obj, code=200):
        body = to_json(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def _login_page(self, error="", code=200):
        body = LOGIN_PAGE.replace("{error}", f'<p class="err">{error}</p>' if error else "").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":  # unauthenticated, for Coolify's health check
            try:
                to_json({**state, "config": cfg})  # what /api/state sends: if that can't be encoded, the dashboard is down
            except Exception as e:
                return self._json({"ok": False, "error": type(e).__name__}, 500)  # type only: no login here
            return self._json({"ok": True})
        if self.path == "/" and not self._signed_in():
            return self._login_page("" if PASSWORD else NO_PASSWORD)  # a sign-in page (sets a cookie) instead of the browser's basic-auth popup
        if not self._auth():
            return
        if self.path == "/":
            body = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/savings":  # daily history
            self._json([{"day": d, "saved": round(v, 2), "kwh": round(k, 2), "solar1_kwh": round(s1 or 0, 2),
                         "solar2_kwh": round(s2 or 0, 2), "cost_without": cw, "grid_cost": gc}
                        for d, v, k, s1, s2, cw, gc in db.daily_savings()])
        elif self.path.startswith("/api/day"):  # /api/day?date=YYYY-MM-DD (default today)
            now = datetime.now(TZ)
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                day = datetime.strptime(q.get("date", [now.date().isoformat()])[0], "%Y-%m-%d").date()
            except ValueError:
                return self._json({"error": "date must be YYYY-MM-DD"}, 400)
            first = db.first_reading_ts()
            cap = state.get("cap_wh") or DPU_WH * 5
            self._json({**day_data(day, now, cap), "today": now.date().isoformat(),
                        "first": first and datetime.fromtimestamp(first, TZ).date().isoformat()})
        elif self.path.startswith("/api/range"):  # /api/range?start=YYYY-MM-DD&days=N: daily totals for the week/month charts
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                start, days = datetime.strptime(q["start"][0], "%Y-%m-%d").date(), int(q["days"][0])
                if not 1 <= days <= 31:
                    raise ValueError
            except (KeyError, ValueError):
                return self._json({"error": "start must be YYYY-MM-DD and days 1-31"}, 400)
            self._json({"days": range_data(start, days), "today": datetime.now(TZ).date().isoformat()})
        elif self.path == "/api/state":
            self._json({**state, "config": cfg, "rate_plan": plan_source(), "demo": DEMO})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path == "/login":
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            user, pw = form.get("user", [""])[0], form.get("password", [""])[0]
            if not PASSWORD:  # only reached through a proxy: there's nothing to sign in with
                return self._login_page(NO_PASSWORD, 401)
            if not matches(user, pw):
                slow_fail()
                return self._login_page("Wrong username or password", 401)
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""  # HTTPS via Coolify's proxy
            self.send_response(303)
            self.send_header("Set-Cookie", f"hp_session={make_session()}; Max-Age={SESSION_DAYS * 86400}; Path=/; HttpOnly; SameSite=Lax{secure}")
            self.send_header("Location", "/")
            self.end_headers()
            return
        if not self._auth():
            return
        # Browsers can't send application/json cross-site without a CORS preflight, so this blocks
        # other sites from riding on your saved login to flip grid charging (CSRF).
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._json({"error": "Content-Type must be application/json"}, 415)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/api/config":
                with lock:
                    new, plan = dict(cfg), None  # check the whole change before applying any of it
                    for k, v in body.items():
                        if k == "rate_plan":
                            try:
                                text = json.loads(v)
                            except (TypeError, ValueError) as e:
                                raise ValueError(f"rate plan is not valid JSON: {e}")
                            if text != plan_source():
                                plan = planner.load_plan(text)  # raises ValueError naming the problem
                        elif k in ("mode", "bal_mode", "hold_mode") and v in ("off", "dry-run", "auto"):
                            new[k] = v
                        elif k == "storm_mode" and isinstance(v, bool):
                            new[k] = v
                        elif k in NUMERIC:
                            v = float(v)
                            if (v < 0 and k not in ("lat", "lon")) or (k in ("min_soc", "min_soc_cloudy", "bal_full_soc", "bal_release_soc", "bal_max_spread", "outage_reserve_soc", "wind_reserve_soc") and v > 100):
                                raise ValueError(f"{k} out of range")
                            new[k] = v
                        else:
                            raise ValueError(f"unknown or invalid setting {k}")
                    if new["bal_max_spread"] <= 3:  # it resumes once within 3%
                        raise ValueError("DPU spread limit must be more than 3%")
                    if new["bal_release_soc"] >= new["bal_full_soc"]:
                        raise ValueError("DPU 2 resume level must be below its pause level")
                    if new["storm_mode"] != cfg["storm_mode"]:
                        state["windSet"] = None  # change the reserves now, not up to 15 min after the last write
                    from_auto = cfg["mode"] == "auto" and new["mode"] != "auto"
                    if from_auto and state.get("leader") and cfg["charging_by_us"] and state["status"]:
                        set_force_charge(state["status"], False)  # nothing would stop our charge at 3 PM; if this fails, stay in Auto
                        new["charging_by_us"] = False
                    to_auto = new["mode"] == "auto" and cfg["mode"] != "auto"
                    if plan:
                        save_plan(plan)
                        log(f"Rate plan changed to {plan['name']}: cheap window "
                            f"{hm12(plan['window']['offpeak_start'])}-{hm12(plan['window']['offpeak_end'])}")
                    cfg.update(new)
                    save_cfg()
                    log(f"Settings changed: { {k: v for k, v in body.items() if k != 'rate_plan'} }")
                    if to_auto and state["status"]:  # switching to Auto takes control (latest wins)
                        update_control(state["status"], force=True)
            elif self.path == "/api/lease":  # other copies ask this referee for control
                if LEADER_URL:
                    raise ValueError("this copy is not the control referee")
                holder = str(body.get("holder", ""))[:64]
                if not holder:
                    raise ValueError("holder required")
                if body.get("peek"):
                    return self._json({"holder": db.peek_lease(time.time(), LEASE_TTL)})
                return self._json({"holder": db.claim_lease(holder, time.time(), LEASE_TTL, bool(body.get("force")))})
            elif self.path == "/api/take-control":
                if state["status"] is None:
                    raise ValueError("no panel data yet")
                if cfg["mode"] != "auto":
                    raise ValueError("switch this copy to Auto to take control")
                with lock:
                    update_control(state["status"], force=True)
            elif self.path == "/api/force":
                manual_force(bool(body.get("on")))
            else:
                return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": str(e)}, 400)
        try:
            tick()  # refresh the dashboard now
        except Exception as e:  # the change already went through; show the panel error in the banner instead
            state["error"] = str(e) if isinstance(e, PanelStale) else f"{type(e).__name__}: {e}"
        self._json({"ok": True})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if HOST != "127.0.0.1" and not PASSWORD:
        raise SystemExit(f"Refusing to listen on {HOST} without DASHBOARD_PASSWORD: this app can switch grid charging.")
    port = int(os.environ.get("PORT", 8787))
    print(f"{'DEMO mode' if DEMO else 'Panel ' + (SN or 'auto-detect')} - http://{HOST}:{port} - data in {DATA_DIR}"
          + (" - login required" if PASSWORD else ""), flush=True)
    # Starting up in Auto claims control: the most recently started Auto copy wins.
    holder = lease(force=True) if cfg["mode"] == "auto" else lease(peek=True)
    print(f"Control: {INSTANCE} {'took control' if holder == INSTANCE else 'on standby, holder: ' + str(holder)}"
          f" (referee: {LEADER_URL or 'this copy'})", flush=True)
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer((HOST, port), Handler).serve_forever()
