"""Location at the current price (CMP) and the running candle in the trends. Zones stay on closed candles; only the
nearest HTF zones, the curve, the market state and the side follow the CMP (live price, else the newest 5 minute close)."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app import live, settings_store
from app.data.sync import upsert_candles
from app.db import SessionLocal
from app.engine import gtf, location, locprice, plan, result
from app.jobs import scanpool
from app.jobs import scheduler as jobs
from app.main import app
from app.models import Candle, Setting, TradePlan, Zone
from app.sim import paper
from tests.test_z_other_ltf_zones import T0, seed, snap

MARKET = datetime(2026, 12, 8, 11, 0)          # a Tuesday, market open


@pytest.fixture
def market(monkeypatch):
    monkeypatch.setattr(locprice, "now_ist", lambda: MARKET)
    locprice.HINT.clear()
    yield
    locprice.HINT.clear()


def th(**kw):
    return {"trend_running_candle": True, "itf_rule": "pct", "itf_slope_pct": 0.05, "direction_rule": "location",
            "min_htf_score": 0, "htf_zone_pick": "any", **kw}


# ---- the CMP ----------------------------------------------------------------------------------------------------
def test_cmp_live_then_newest_5m_close_then_the_close(market):
    key = "NSE_EQ|LOCCMP1"
    with SessionLocal() as db:
        db.execute(delete(Candle).where(Candle.instrument_key == key)); db.commit()
        last_30m = datetime(2026, 12, 8, 10, 0)                 # closed at 10:30
        assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET) == {"price": 990.0, "source": "close", "ts": datetime(2026, 12, 8, 10, 30)}
        upsert_candles(db, key, "5m", [{"ts": datetime(2026, 12, 8, 10, 50), "open": 995, "high": 998, "low": 994, "close": 997.0, "volume": 1, "oi": 0}])
        got = locprice.current(db, key, 990.0, last_30m, "30m", MARKET)
        assert got == {"price": 997.0, "source": "5m", "ts": datetime(2026, 12, 8, 10, 55)}     # the running candle's last price
        locprice.HINT[key] = (1000.0, MARKET - timedelta(seconds=20))
        assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET)["source"] == "live"
        assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET)["price"] == 1000.0
        locprice.HINT[key] = (1000.0, MARKET - timedelta(minutes=5))                     # too old: not live
        assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET)["source"] == "5m"
        assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET - timedelta(days=3))["source"] != "live"   # a scan for an earlier day
        assert locprice.current(db, key, 990.0, datetime(2026, 12, 8, 10, 55), "5m", MARKET)["source"] == "close"  # no newer 5 minutes
        settings_store.put(db, "location_price", "close")
        try:
            assert locprice.current(db, key, 990.0, last_30m, "30m", MARKET)["source"] == "close"
        finally:
            db.execute(delete(Setting).where(Setting.key == "location_price")); db.commit()
        db.execute(delete(Candle).where(Candle.instrument_key == key)); db.commit()


def test_running_means_a_new_candle_has_started():
    assert locprice.running(datetime(2026, 11, 1), "1mo", datetime(2026, 12, 8, 11, 0))            # November closed: December runs
    assert not locprice.running(datetime(2026, 12, 8, 10, 0), "1h", datetime(2026, 12, 8, 10, 40))  # the 10:00 hour is still open
    assert locprice.running(datetime(2026, 12, 8, 9, 15), "1h", datetime(2026, 12, 8, 10, 40))
    assert not locprice.running(None, "1d", MARKET) and not locprice.running(MARKET, "1d", None)


# ---- the running candle in the trends ------------------------------------------------------------------------------
def test_running_candle_counts_in_the_htf_and_itf_trends():
    d = SimpleNamespace(side="demand", proximal=880.0, distal=850.0, status="fresh", touches=0, score=7, base_count=1, has_gap=False,
                        legout_body=0.8, legout_count=1, in_visit=False)
    s = SimpleNamespace(side="supply", proximal=1080.0, distal=1100.0, status="fresh", touches=0, score=7, base_count=1, has_gap=False,
                        legout_body=0.8, legout_count=1, in_visit=False)
    # Two old closes above the supply's distal line (1100), then 18 quiet ones: with 20 closed closes it is an uptrend.
    # With the running candle counted, the newest 19 closed + the running one are read: the oldest break drops out.
    htf = np.array([1105.0, 1106.0] + [900.0] * 18)
    itf = np.array([1000.0] * 60)                           # flat: sideways
    closed = gtf.context([d, s], htf, itf, 1090.0, th())
    assert closed["htf_trend"] == "UPTREND" and closed["itf_trend"] == "SIDEWAYS"
    run = gtf.context([d, s], htf, itf, 1090.0, th(), (True, True))
    assert run["htf_trend"] == "SIDEWAYS"                   # only one break left in the 20 read
    assert run["itf_trend"] == "UP"                         # the running week at 1090 lifts the 50 SMA
    off = gtf.context([d, s], htf, itf, 1090.0, th(trend_running_candle=False), (True, True))
    assert off["htf_trend"] == "UPTREND" and off["itf_trend"] == "SIDEWAYS"


# ---- plans and results at the CMP --------------------------------------------------------------------------------
def test_plans_and_results_follow_the_cmp(market):
    """DAILY mode: HTF demand 500 (480), supply 620 (640): LOW 500-540, EQUILIBRIUM 540-580, HIGH 580-620.
    The last 30 min close is 530 (LOW, buy); live 600 is HIGH: a sell, and the buy plans are withdrawn."""
    key = "NSE_EQ|LOCCMP2"
    with SessionLocal() as db:
        ids = seed(db, key, extra=False)
        t = settings_store.thresholds(db, "30m")
        plan.refresh(db, key, "30m", snap(530.0), t, T0)
        db.commit()
        first = plan.current_plan(db, ids[0], "DAILY")
        assert first.status == "pending" and first.context["curve"] == "LOW" and first.context["cmp_source"] == "close"
        s = {**snap(530.0), "loc": {"price": 600.0, "source": "live", "ts": MARKET}}
        plan.refresh(db, key, "30m", s, t, T0)
        db.commit()
        assert plan.current_plan(db, ids[0], "DAILY").status == "cancelled"
        locprice.HINT[key] = (600.0, MARKET - timedelta(seconds=10))
        r = result.build(db, key, "DAILY")
        assert (r["cmp"], r["cmp_source"], r["curve"], r["trade_side"], r["ltf_close"]) == (600.0, "live", "HIGH", "SELL", 530.0)
        locprice.HINT[key] = (530.0, MARKET - timedelta(seconds=10))
        r = result.build(db, key, "DAILY")
        assert (r["curve"], r["trade_side"]) == ("LOW", "BUY") and r["running"] == {"htf": True, "itf": True}


def test_a_pending_order_of_a_withdrawn_plan_is_cancelled_with_the_reason(monkeypatch):
    z = SimpleNamespace(status="fresh")
    first = SimpleNamespace(status="cancelled", mode="DAILY")
    db = SimpleNamespace(get=lambda model, i: first if model is TradePlan else z)
    monkeypatch.setattr(paper, "current_plan", lambda db, zone_id, mode=None: SimpleNamespace(status="cancelled"))
    order = SimpleNamespace(plan_id=1, zone_id=2, status="pending", note=None)
    assert paper._refresh_order(db, order) is False
    assert order.status == "cancelled" and order.note.startswith("plan withdrawn")


# ---- the 5 minute recheck -----------------------------------------------------------------------------------------
def card(prox, dist):
    return {"proximal": prox, "distal": dist}


def test_recheck_finds_a_zone_passed_a_band_change_and_the_hourly_refresh():
    base = {"demand_zone": card(880, 850), "supply_zone": card(1080, 1100), "market_state": "NORMAL", "curve": "EQUILIBRIUM"}
    fresh = MARKET - timedelta(minutes=5)
    assert location.why_changed(base, "DAILY", 1000, fresh, MARKET) is None
    assert "past the HTF supply" in location.why_changed(base, "DAILY", 1105, fresh, MARKET)
    assert "past the HTF demand" in location.why_changed(base, "DAILY", 840, fresh, MARKET)
    assert location.why_changed(base, "DAILY", 1025, fresh, MARKET) == "price 1025 moved from EQUILIBRIUM to HIGH"
    assert location.why_changed(base, "DAILY", 1015, fresh, MARKET) is None        # 1.7 past the 1013.3 edge: within 10% of a band
    assert location.why_changed(base, "MONTHLY", 1000, fresh, MARKET) is None
    assert location.why_changed(base, "MONTHLY", 1000, MARKET - timedelta(minutes=61), MARKET).startswith("hourly")
    assert location.why_changed(base, "DAILY", 1000, MARKET - timedelta(minutes=61), MARKET) is None    # its LTF closes every 30 min


def test_recheck_job_replans_only_what_changed(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs.data_sync, "now_ist", lambda: MARKET)
    monkeypatch.setattr(live, "state", {**live.state, "last_poll": MARKET - timedelta(seconds=30), "prices": {"NSE_EQ|A": 1, "NSE_EQ|B": 2}})
    monkeypatch.setattr(jobs.status, "ready_keys", lambda db, keys: ["NSE_EQ|A", "NSE_EQ|B"])
    monkeypatch.setattr(location, "find", lambda db, prices, now: [("NSE_EQ|A", ["30m"], ["DAILY: price 1025 moved from EQUILIBRIUM to HIGH"])])

    async def scan(key, force=True, now=None, timeframes=None):
        calls.append((key, force, timeframes))
    monkeypatch.setattr(jobs.scanpool, "scan", scan)
    todo = asyncio.run(jobs.location_recheck(None, MARKET))
    assert calls == [("NSE_EQ|A", True, ["30m"])] and len(todo) == 1
    assert live.state["location"]["replanned"] == 1 and "HIGH" in live.state["location"]["why"][0]
    calls.clear()
    assert asyncio.run(jobs.location_recheck(None, datetime(2026, 12, 8, 20, 0))) is None and calls == []    # market closed


def test_find_puts_location_changes_before_refreshes(monkeypatch):
    rows = [SimpleNamespace(instrument_key="NSE_EQ|R", mode="MONTHLY", updated_at=MARKET - timedelta(hours=2),
                            data={"demand_zone": card(880, 850), "supply_zone": card(1080, 1100), "market_state": "NORMAL", "curve": "EQUILIBRIUM"}),
            SimpleNamespace(instrument_key="NSE_EQ|U", mode="DAILY", updated_at=MARKET,
                            data={"demand_zone": card(880, 850), "supply_zone": card(1080, 1100), "market_state": "NORMAL", "curve": "EQUILIBRIUM"})]
    db = SimpleNamespace(scalars=lambda q: SimpleNamespace(all=lambda: rows))
    out = location.find(db, {"NSE_EQ|R": 1000, "NSE_EQ|U": 1090}, MARKET)
    assert [k for k, _, _ in out] == ["NSE_EQ|U", "NSE_EQ|R"] and out[0][1] == ["30m"] and out[1][1] == ["1d"]


def test_a_scan_worker_gets_the_live_price(monkeypatch):
    got = []

    async def call(key, fn, *args):
        got.append(args)
    monkeypatch.setattr(scanpool, "call", call)
    monkeypatch.setattr(locprice, "hint", lambda key: (1000.0, MARKET))
    asyncio.run(scanpool.scan("NSE_EQ|A", True, MARKET, ["30m"]))
    assert got == [("NSE_EQ|A", True, MARKET, ["30m"], (1000.0, MARKET))]


# ---- settings and pages -------------------------------------------------------------------------------------------
def test_settings_and_pages():
    with TestClient(app) as c:
        assert c.put("/api/settings", json={"location_price": "now"}).status_code == 400
        assert c.put("/api/settings", json={"trend_running_candle": "yes"}).status_code == 400
        try:
            ok = c.put("/api/settings", json={"location_price": "close", "trend_running_candle": False}).json()
            assert ok["location_price"] == "close" and ok["trend_running_candle"] is False
        finally:
            with SessionLocal() as db:
                db.execute(delete(Setting).where(Setting.key.in_(("location_price", "trend_running_candle")))); db.commit()
        assert c.get("/api/settings").json()["location_price"] == "cmp"
        page = c.get("/settings").text
        assert 'id="location_price"' in page and 'id="trend_running_candle"' in page
        tc = c.get("/static/js/tradechart.js").text
        assert "/api/forming/" in tc and "last !== forming" in tc
        assert "Price used for location (CMP)" in c.get("/static/js/chart.js").text
        assert "location" in c.get("/api/live/feed").json()
