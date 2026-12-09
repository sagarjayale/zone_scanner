"""The option's own candles for the option paper chart popup: real Upstox candles of the contract, saved once,
the forming candle last, an expired contract via Upstox Plus, the live update and the clean-up."""
import asyncio
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.main import app
from app.models import Candle, OptionPaperTrade
from app.sim import optioncandles as oc

NOW = datetime(2026, 12, 3, 11, 2)          # a Thursday, market open
KEY, UNDER = "NSE_FO|TESTOC1", "NSE_EQ|TESTOCU"


def bar(ts, p):
    return {"ts": ts, "open": p, "high": p + 1, "low": p - 1, "close": p + 0.5, "volume": 100, "oi": 5}


class Fake:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail
        self.throttles = {}

    async def close(self):
        return None

    async def ltp(self, keys):
        return {}

    async def historical(self, key, unit, n, to, frm):
        self.calls.append(("historical", key, n, frm, to))
        if self.fail:
            raise RuntimeError("401 token")
        return [bar(datetime(2026, 12, 2, 9, 15) + timedelta(minutes=5 * i), 10 + i) for i in range(3)]

    async def intraday(self, key, unit, n):
        self.calls.append(("intraday", key, n))
        return [bar(datetime(2026, 12, 3, 10, 50), 20), bar(datetime(2026, 12, 3, 10, 55), 21), bar(datetime(2026, 12, 3, 11, 0), 22)]

    async def expired_option_contracts(self, key, expiry):
        self.calls.append(("contracts", key, expiry))
        if self.fail:
            raise RuntimeError("403 not enabled for your subscription")
        return [{"instrument_key": "NSE_FO|EXP1|25-11-2026", "strike_price": 500.0, "instrument_type": "CE"},
                {"instrument_key": "NSE_FO|EXP2|25-11-2026", "strike_price": 500.0, "instrument_type": "PE"}]

    async def expired_candles(self, key, interval, to, frm):
        self.calls.append(("expired", key, interval))
        return [bar(datetime(2026, 11, 20, 9, 15), 7), bar(datetime(2026, 11, 20, 9, 20), 8)]


def trade(db, **kw):
    t = OptionPaperTrade(status="open", underlying_key=UNDER, symbol="TOC", signal="BUY", option_key=KEY, option_label="TOC 30 DEC 500 CE",
                         option_type="CE", strike=500.0, expiry="2026-12-30", entry=500, stop=490, target=530, lots=1, lot_size=100, quantity=100,
                         created_at=datetime(2026, 12, 2, 9, 30), fill_ts=datetime(2026, 12, 2, 9, 40), fill_premium=11.0, fill_spot=500,
                         est_stop=6.0, est_target=25.0, risk_amount=500, archived=True, **kw)
    db.add(t)
    db.commit()
    return t


def clear(db):
    db.execute(delete(OptionPaperTrade).where(OptionPaperTrade.underlying_key == UNDER))
    db.execute(delete(Candle).where(Candle.instrument_key.like("NSE_FO|TESTOC%") | Candle.instrument_key.like("NSE_FO|EXP%")))
    db.commit()
    oc._last.clear()
    oc._done.clear()


def test_live_contract_saves_closed_candles_and_returns_the_forming_one_last():
    with SessionLocal() as db:
        clear(db)
        t = trade(db)
        f = Fake()
        out = asyncio.run(oc.candles(db, f, t, "5m", NOW))
        assert [c[0] for c in f.calls] == ["historical", "intraday"]
        assert f.calls[0][3] == datetime(2026, 11, 27).date() and f.calls[0][4] == datetime(2026, 12, 2).date()   # 5 days before, up to yesterday
        assert out["source"] == "upstox" and out["seconds"] == 300 and out["note"] is None
        assert len(out["candles"]) == 6 and out["candles"][-1]["forming"] and out["candles"][-1]["close"] == 22.5
        saved = db.scalar(select(func.count()).select_from(Candle).where(Candle.instrument_key == KEY, Candle.timeframe == "o5m"))
        assert saved == 5                                            # the forming 11:00 candle is not saved
        again = asyncio.run(oc.candles(db, f, t, "5m", NOW + timedelta(seconds=5)))
        assert len(f.calls) == 2 and len(again["candles"]) == 5 and again["source"] == "saved"   # within 20 s: no new Upstox call
        asyncio.run(oc.candles(db, f, t, "5m", NOW + timedelta(seconds=25)))
        assert len(f.calls) == 4                                     # an open trade asks again after 20 s
        clear(db)


def test_closed_trade_is_fetched_once_and_errors_become_a_note():
    with SessionLocal() as db:
        clear(db)
        t = trade(db, exit_ts=datetime(2026, 12, 2, 14, 0), exit_premium=18.0)
        t.status = "closed"
        db.commit()
        f = Fake()
        out = asyncio.run(oc.candles(db, f, t, "15m", NOW))
        assert [c[0] for c in f.calls] == ["historical"] and len(out["candles"]) == 3
        asyncio.run(oc.candles(db, f, t, "15m", NOW + timedelta(hours=3)))
        assert len(f.calls) == 1                                     # fully saved: never asked again
        bad = asyncio.run(oc.candles(db, Fake(fail=True), t, "1m", NOW))
        assert bad["candles"] == [] and "Could not get the option's candles" in bad["note"]
        clear(db)


def test_expired_contract_uses_upstox_plus_or_says_it_cannot():
    with SessionLocal() as db:
        clear(db)
        t = trade(db, exit_ts=datetime(2026, 11, 20, 14, 0), exit_premium=9.0)
        t.status, t.expiry, t.created_at, t.fill_ts = "closed", "2026-11-25", datetime(2026, 11, 20, 9, 15), datetime(2026, 11, 20, 9, 16)
        db.commit()
        f = Fake()
        out = asyncio.run(oc.candles(db, f, t, "5m", NOW))
        assert ("expired", "NSE_FO|EXP1|25-11-2026", "5minute") in f.calls     # the CE of strike 500, not the PE
        assert len(out["candles"]) == 2
        oc._done.clear(); oc._last.clear()
        db.execute(delete(Candle).where(Candle.instrument_key == KEY)); db.commit()
        no = asyncio.run(oc.candles(db, Fake(fail=True), t, "5m", NOW))
        assert no["candles"] == [] and "not available after expiry without Upstox Plus" in no["note"]
        clear(db)


def test_live_bar_and_window():
    bars = [{"ts": datetime(2026, 12, 3, 11, 0), "open": 10, "high": 11, "low": 9, "close": 10}]
    oc.live_bar(bars, 12.0, datetime(2026, 12, 3, 11, 3, 20), 300)
    assert len(bars) == 1 and bars[0]["high"] == 12 and bars[0]["close"] == 12
    oc.live_bar(bars, 8.0, datetime(2026, 12, 3, 11, 5, 1), 300)
    assert len(bars) == 2 and bars[1]["ts"] == datetime(2026, 12, 3, 11, 5) and bars[1]["open"] == 8
    t = OptionPaperTrade(created_at=datetime(2026, 12, 1, 10), fill_ts=None, exit_ts=None, expiry="2026-12-30")
    assert oc.window(t, "1m", NOW) == (datetime(2026, 11, 29).date(), NOW.date())
    t.expiry = "2026-12-02"                                          # never past the expiry day
    assert oc.window(t, "5m", NOW)[1] == datetime(2026, 12, 2).date()


def test_route_and_prune(monkeypatch):
    with SessionLocal() as db:
        clear(db)
        tid = trade(db).id
    monkeypatch.setattr("app.main.client", Fake())
    monkeypatch.setattr("app.main.data_sync.now_ist", lambda: NOW)
    with TestClient(app) as c:
        d = c.get(f"/api/option-paper/{tid}/candles?tf=5m").json()
        assert d["tf"] == "5m" and len(d["candles"]) == 6 and d["option_key"] == KEY
        assert c.get(f"/api/option-paper/{tid}/candles?tf=7m").json()["tf"] == "5m"     # an unknown size falls back to 5m
        assert c.get("/api/option-paper/99999999/candles").status_code == 404
    with SessionLocal() as db:
        t = db.get(OptionPaperTrade, tid)
        t.expiry = "2026-11-20"                                      # expired 13 days before NOW
        db.commit()
        assert oc.prune(db, NOW) == 5
        assert db.scalar(select(func.count()).select_from(Candle).where(Candle.instrument_key == KEY)) == 0
        clear(db)


def test_popup_and_section_filters_on_the_pages():
    with TestClient(app) as c:
        o = c.get("/option-paper").text
        for part in ("open", "pending", "signals", "closed"):
            assert f'id="o-scores-{part}"' in o
        assert 'id="view-ochart"' in o and 'data-tab="both"' in o and 'data-tf="1m"' in o and "optionchart.js" in o and 'id="view-live"' in o
        p = c.get("/paper").text
        for part in ("open", "pending", "closed"):
            assert f'id="p-scores-{part}"' in p
        js = c.get("/static/js/optionchart.js").text
        assert "function tick(" in js and "HistogramSeries" in js and "createSeriesMarkers" in js
        oj = c.get("/static/js/optionpaper.js").text
        assert "/candles?tf=" in oj and "OptionChart.tick" in oj and "TradeChart.tick" in oj and 'keepIn("closed")' in oj
        assert "TradeChart.tick" in c.get("/static/js/paper.js").text and "function tick(" in c.get("/static/js/tradechart.js").text
