"""Body size order of a zone, the HTF trend after the zone formed, the curve in an expansion, one job of each kind with
Stop, today's daily candle from 5-minute candles, and the EYE visit wording."""
import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULTS, FETCHED
from app.data import sync as data_sync
from app.db import SessionLocal
from app.engine import eye, gtf
from app.engine.detect import body_order
from app.jobs import runner
from app.main import app
from app.models import Candle, Job
from tests.test_engine import marked

# ---- A. body size order --------------------------------------------------------------------------------------------
LEG_IN, BASE = (120, 121, 99, 100), (101, 102.5, 99.5, 100.5)      # leg-in body 20, base body 0.5


def test_strict_order_leg_out_then_leg_in_then_base():
    big = (101, 126, 100, 125)                                       # leg-out body 24 > 20 > 0.5
    assert marked([LEG_IN, BASE, big], marking_rule="scanner", body_size_rule="strict") == ("DBR", 101.0, 99.5, "base")
    smaller = (101, 118, 100, 117)                                   # leg-out body 16 < leg-in 20
    assert marked([LEG_IN, BASE, smaller], marking_rule="scanner", body_size_rule="strict") == "leg-out body 16 is not bigger than leg-in body 20"
    small_in, big_base = (104, 105, 99, 100), (100.5, 107, 95, 105.5)   # leg-in body 4, base body 5
    assert marked([small_in, big_base, big], marking_rule="scanner", body_size_rule="strict") == "leg-in body 4 is not bigger than base body 5"


def test_soft_order_and_off():
    near = (101, 118, 100, 117)                                      # 16 = 0.8 x 20: soft takes it
    assert marked([LEG_IN, BASE, near], marking_rule="scanner", body_size_rule="soft") == ("DBR", 101.0, 99.5, "base")
    short = (101, 117, 100, 116)                                     # 15 < 16
    assert marked([LEG_IN, BASE, short], marking_rule="scanner", body_size_rule="soft") == "leg-out body 15 is below 0.8 x leg-in body 20"
    assert marked([LEG_IN, BASE, short], marking_rule="scanner", body_size_rule="soft", body_soft_ratio=0.7)[0] == "DBR"
    assert marked([LEG_IN, BASE, short], marking_rule="scanner", body_size_rule="off")[0] == "DBR"
    assert DEFAULTS["body_size_rule"] == "strict" and DEFAULTS["body_soft_ratio"] == 0.8


def test_acmesolar_monthly_bodies():
    """The monthly zone 442 to 366.3: leg-in body 37, bases 42 and 38, leg-out 26. Rejected by both orders."""
    o = np.array([400.0, 400.0, 420.0, 420.0])
    c = np.array([437.0, 442.0, 382.0, 446.0])          # leg-in +37, base +42 (wide range), base -38, leg-out +26
    assert body_order(3, 0, [1, 2], o, c, {"body_size_rule": "strict"}) == "leg-out body 26 is not bigger than leg-in body 37"
    assert body_order(3, 0, [1, 2], o, c, {"body_size_rule": "soft"}) == "leg-in body 37 is not bigger than base body 42"
    assert body_order(3, 0, [1, 2], o, c, {"body_size_rule": "off"}) is None


def test_settings_check_the_body_rule():
    with TestClient(app) as cl:
        assert cl.put("/api/settings", json={"body_size_rule": "maybe"}).status_code == 400
        assert cl.put("/api/settings", json={"body_soft_ratio": 0}).status_code == 400
        assert cl.put("/api/settings", json={"body_soft_ratio": "0.75"}).json()["body_soft_ratio"] == 0.75
        assert cl.put("/api/settings", json={"body_size_rule": "soft"}).json()["body_size_rule"] == "soft"
        cl.put("/api/settings", json={"body_size_rule": "off", "body_soft_ratio": 0.8})       # back to what the other tests use
        page = cl.get("/settings").text
        assert 'id="body_size_rule"' in page and 'id="body_soft_ratio"' in page


# ---- B. HTF trend: only closes after the zone formed, beyond its distal line ----------------------------------------
T = datetime(2025, 11, 1)


def z(side, prox, dist, made):
    return SimpleNamespace(side=side, proximal=float(prox), distal=float(dist), created_ts=made, status="fresh", touches=0, score=7,
                           base_count=2, has_gap=False, legout_body=0.8, legout_count=1, in_visit=False)


def months(n, start=datetime(2024, 4, 1)):
    out, d = [], start
    for _ in range(n):
        out.append(d)
        d = (d.replace(day=28) + timedelta(days=5)).replace(day=1)
    return out


def test_closes_before_the_zone_do_not_count():
    """ACMESOLAR-like: the demand 442/366.3 formed in Nov 2025. Closes of 2024 below 366 came before it existed."""
    demand = z("demand", 442, 366.3, T)
    ts = months(20)                                                   # Apr 2024 .. Nov 2025
    closes = np.array([250.0, 260.0, 300.0] + [500.0] * 17)
    assert gtf.htf_trend(closes, demand, None) == "DOWNTREND"         # without times: still beyond the distal, counted
    assert gtf.htf_trend(closes, demand, None, ts) == "SIDEWAYS"       # with times: all three were before the zone
    late = np.array([500.0] * 18 + [350.0, 340.0])                   # but two closes below it after it formed: a downtrend
    ts2 = months(20, datetime(2024, 6, 1))
    assert ts2[-1] > T and gtf.htf_trend(late, demand, None, ts2) == "DOWNTREND"
    inside = np.array([500.0] * 18 + [400.0, 380.0])                 # inside the zone, not beyond the distal: not a break
    assert gtf.htf_trend(inside, demand, None, ts2) == "SIDEWAYS"


def test_context_uses_the_times_and_expansion_has_no_thirds():
    demand = z("demand", 442, 366.3, T)
    ts = months(20)
    closes = np.array([250.0, 260.0, 300.0] + [500.0] * 17)
    up = np.linspace(400, 560, 80)
    th = dict(DEFAULTS, trend_running_candle=False)
    ctx = gtf.context([demand], closes, up, 520.0, th, htf_ts=ts)
    assert (ctx["market_state"], ctx["curve"], ctx["htf_trend"], ctx["side"]) == ("BULLISH_EXPANSION", "EXPANSION", "SIDEWAYS", "BUY")
    old = gtf.context([demand], closes, up, 520.0, th)                # without the times the old closes still block the buy
    assert (old["htf_trend"], old["side"]) == ("DOWNTREND", "NONE")


# ---- D. jobs --------------------------------------------------------------------------------------------------------
def test_one_job_of_a_kind_and_stop():
    async def scenario():
        gate = asyncio.Event()
        done = []

        async def slow(db, report):
            report("working")
            await gate.wait()
            done.append(1)

        first = runner.start_job("test kind", slow)
        again = runner.start_job("test kind", slow)                  # a second press returns the running job
        assert again == first and runner.running_id("test kind") == first
        await asyncio.sleep(0.05)
        assert runner.request_stop(first) is True
        gate.set()
        for _ in range(100):
            if runner.running_id("test kind") is None:
                break
            await asyncio.sleep(0.02)
        with SessionLocal() as db:
            j = db.get(Job, first)
            assert (j.status, j.error) == ("stopped", "stopped on request")
        assert runner.request_stop(first) is False                   # nothing running any more

        from app.jobs.scheduler import each_instrument
        seen = []

        async def many(db, report):
            async def one(key):
                seen.append(key)
                if key == "A":
                    runner.request_stop(runner.CURRENT.get())
            await each_instrument([chr(65 + i) for i in range(30)], one, report)

        jid = await runner.run_job("test many", many)
        with SessionLocal() as db:
            assert db.get(Job, jid).status == "stopped"
        assert "A" in seen and len(seen) < 30                        # stops before the stocks not started
        third = runner.start_job("test kind", slow)                  # a new one may start now
        assert third != first
        gate.set()
        await asyncio.sleep(0.05)
    asyncio.run(scenario())


def test_left_over_jobs_and_the_stop_api():
    with SessionLocal() as db:
        db.add(Job(type="sync and scan", status="running", started_at=datetime(2026, 12, 1, 10)))
        db.commit()
        left = db.query(Job).filter(Job.status == "running").order_by(Job.id.desc()).first().id
    with TestClient(app) as cl:                                        # start-up closes it
        jobs = {j["id"]: j for j in cl.get("/api/jobs").json()}
        assert jobs[left]["status"] == "stopped" and "restart" in jobs[left]["error"] and jobs[left]["can_stop"] is False
        assert cl.post(f"/api/jobs/{left}/stop").status_code == 400
        assert cl.post("/api/jobs/99999999/stop").status_code == 404
        with SessionLocal() as db:                                    # a row marked running that this app is not running
            db.add(Job(type="scan", status="running", started_at=datetime(2026, 12, 1, 11)))
            db.commit()
            ghost = db.query(Job).filter(Job.status == "running").order_by(Job.id.desc()).first().id
        r = cl.post(f"/api/jobs/{ghost}/stop").json()
        assert r["status"] == "stopped" and r["stopping"] is False
        assert "Stop" in open("app/web/js/settings.js").read() and "/stop" in open("app/web/js/settings.js").read()


# ---- E. today's daily candle from the 5-minute candles ---------------------------------------------------------------
KEY = "NSE_EQ|DAILYFROM5"
DAY = date(2026, 12, 11)                 # a Friday: the week is complete at its close


def five(day, n=75, start=1000.0):
    rows, t, p = [], datetime.combine(day, datetime.min.time()).replace(hour=9, minute=15), start
    for i in range(n):
        rows.append({"ts": t, "open": p, "high": p + 3, "low": p - 2, "close": p + 1, "volume": 100.0, "oi": 0.0})
        t, p = t + timedelta(minutes=5), p + 1
    return rows


def test_daily_candle_built_after_the_close_and_replaced_by_the_official_one():
    with SessionLocal() as db:
        prev = datetime.combine(DAY - timedelta(days=1), datetime.min.time())
        data_sync.upsert_candles(db, KEY, "1d", [{"ts": prev, "open": 990.0, "high": 1001.0, "low": 985.0, "close": 999.0, "volume": 1.0, "oi": 0.0}])
        st = data_sync.get_state(db, KEY, "1d")
        st.last_candle_ts = prev
        db.commit()
        data_sync.upsert_candles(db, KEY, "5m", five(DAY))
        assert data_sync.build_today_daily(db, KEY, datetime.combine(DAY, datetime.min.time()).replace(hour=15, minute=20)) is None  # before the close
        out = data_sync.build_today_daily(db, KEY, datetime.combine(DAY, datetime.min.time()).replace(hour=15, minute=40))
        assert out["bars"] == 75 and (out["open"], out["high"], out["low"], out["close"], out["volume"]) == (1000.0, 1077.0, 998.0, 1075.0, 7500.0)
        assert data_sync.provisional_day(db, KEY) == DAY
        today = datetime.combine(DAY, datetime.min.time())
        assert db.get(Candle, (KEY, "1d", today)).close == 1075.0
        assert data_sync.get_state(db, KEY, "1d").last_candle_ts == today
        assert db.query(Candle).filter(Candle.instrument_key == KEY, Candle.timeframe == "1w").count() >= 1   # weekly rebuilt from it
        # The official candle: the closing auction made the close 1084 (0.84% off, more than the split check allows).
        official = {"ts": today, "open": 1000.0, "high": 1085.0, "low": 998.0, "close": 1084.0, "volume": 8000.0, "oi": 0.0}
        evening = today.replace(hour=18, minute=30)
        written = data_sync._store(db, KEY, "1d", FETCHED["1d"], [official], False, DAY, evening)
        assert written == 1                                           # not read as a split
        assert db.get(Candle, (KEY, "1d", today)).close == 1084.0 and data_sync.provisional_day(db, KEY) is None
        assert data_sync.build_today_daily(db, KEY, evening) is None  # the official one is not replaced again
        sat = datetime(2026, 12, 12, 16)
        assert data_sync.build_today_daily(db, KEY, sat) is None


def test_the_schedule_has_the_evening_daily_job():
    from app.jobs import scheduler
    sch = scheduler.build(SimpleNamespace())
    ids = {j.id: j for j in sch.get_jobs()}
    assert ids["end of day"].kwargs == {"daily_from_5m": True}
    assert ids["evening daily"].kwargs == {"timeframes": ["1d"]} and "hour='18'" in str(ids["evening daily"].trigger)


# ---- F. EYE: this visit and a close inside --------------------------------------------------------------------------
E0 = datetime(2026, 11, 1)


def ezone(touches):
    return SimpleNamespace(id=1, side="demand", proximal=575.9, distal=571.0, pattern="DBR", score=5.5, label="TYPE_2_3",
                           status="tested", touches=touches, in_visit=True, created_ts=E0)


def ebar(day, low, close=580.0):
    return (590.0, low, close, E0 + timedelta(days=day))


def test_eye_counts_this_visit_and_flags_a_close_inside():
    candles = [ebar(5, 579), ebar(6, 575), ebar(7, 574), ebar(8, 573, close=578)]     # three candles in a row reached it
    v = eye.side_view([ezone(3)], "demand", 578.0, candles, 1.0, before_limit=0)
    assert (v["state"], v["badge"], v["visit_touches"], v["closed_inside"]) == ("reacting", "first", 3, False)
    inside = candles[:-1] + [ebar(8, 573, close=574.0)]                                # the last one closed inside
    v = eye.side_view([ezone(3)], "demand", 574.0, inside, 1.0, before_limit=0)
    assert (v["state"], v["visit_touches"], v["closed_inside"]) == ("in_zone", 3, True)
    js = open("app/web/js/eyecommon.js").read()
    assert "in a row (this visit)" in js and "Closed inside: used up after this candle" in js
    assert "#t-criteria { grid-template-columns: repeat(3" in open("app/web/css/app.css").read()
