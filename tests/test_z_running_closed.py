"""The running candle when the market is closed: only periods that are not finished, built from stored candles."""
from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

from app.data import forming
from app.data import sync as data_sync
from app.db import SessionLocal
from app.data.resample import resample_daily
from app.main import app

KEY = "NSE_EQ|RUNCLOSED"


def day_row(d, o, h, l, c):
    return {"ts": datetime.combine(d, datetime.min.time()), "open": o, "high": h, "low": l, "close": c, "volume": 10.0, "oi": 0.0}


def fives(d, n=75, p=440.0):
    t, out = datetime.combine(d, datetime.min.time()).replace(hour=9, minute=15), []
    for _ in range(n):
        out.append({"ts": t, "open": p, "high": p + 1, "low": p - 1, "close": p + 0.5, "volume": 1.0, "oi": 0.0})
        t += timedelta(minutes=5)
    return out


def seed(db):
    """Nov 2026 and Dec 1..11 daily candles (weekdays), the weekly/monthly candles of finished periods, and Friday's 5m."""
    rows, d, p = [], date(2026, 11, 2), 400.0
    while d <= date(2026, 12, 11):
        if d.weekday() < 5:
            hi = 452.0 if d == date(2026, 12, 8) else p + 5
            lo = 410.0 if d == date(2026, 12, 2) else p - 5
            rows.append(day_row(d, p, hi, lo, p + 1))
            p += 1
        d += timedelta(days=1)
    rows[-1]["close"] = 438.0                                       # Friday 11 Dec closes at 438
    data_sync.upsert_candles(db, KEY, "1d", rows)
    import pandas as pd
    df = pd.DataFrame(rows)
    sat = datetime(2026, 12, 12, 10)
    for tf in ("1w", "1mo", "3mo", "6mo", "1y"):
        out = resample_daily(df, tf, sat)                            # only finished periods are stored
        data_sync.upsert_candles(db, KEY, tf, out.to_dict("records"))
    data_sync.upsert_candles(db, KEY, "5m", fives(date(2026, 12, 11)))
    from app.config import TF_MINUTES
    from app.data.resample import resample_intraday
    for tf in ("15m", "30m", "1h"):
        out = resample_intraday(pd.DataFrame(fives(date(2026, 12, 11))), TF_MINUTES[tf], sat)
        data_sync.upsert_candles(db, KEY, tf, out.to_dict("records"))
    db.commit()


def test_saturday_running_candles():
    with SessionLocal() as db:
        seed(db)
        month = forming.candle(db, KEY, "1mo", None, datetime(2026, 12, 12, 10), market_open=False)
        assert month["ts"].startswith("2026-12-01") and month["market_open"] is False
        assert (month["open"], month["high"], month["low"], month["close"]) == (421.0, 452.0, 410.0, 438.0)   # 21 November weekdays: Dec 1 opens at 421
        for tf in ("3mo", "6mo", "1y"):                              # the quarter, half year and year are running too
            c = forming.candle(db, KEY, tf, None, datetime(2026, 12, 12, 10), market_open=False)
            assert c is not None and c["close"] == 438.0 and c["high"] >= 452.0
        for tf in ("1d", "1w", "5m", "15m", "30m", "1h"):           # finished and stored: nothing is running
            assert forming.candle(db, KEY, tf, None, datetime(2026, 12, 12, 10), market_open=False) is None, tf
        assert forming.candle(db, "NSE_EQ|NOTHING", "1mo", None, datetime(2026, 12, 12, 10), market_open=False) is None


def test_after_the_close_before_the_daily_candle_is_built():
    """Friday 15:35: today's 5-minute candles are stored but not yet the daily: day and week are shown from them."""
    k = "NSE_EQ|RUNCLOSED2"
    with SessionLocal() as db:
        data_sync.upsert_candles(db, k, "1d", [day_row(date(2026, 12, 10), 430, 436, 428, 433)])
        data_sync.upsert_candles(db, k, "5m", fives(date(2026, 12, 11), p=440.0))
        db.commit()
        now = datetime(2026, 12, 11, 15, 35)
        d = forming.candle(db, k, "1d", None, now, market_open=False)
        assert d["ts"].startswith("2026-12-11") and (d["open"], d["close"]) == (440.0, 440.5)
        w = forming.candle(db, k, "1w", None, now, market_open=False)   # Thu daily + Fri 5-minute candles
        assert w["ts"].startswith("2026-12-07") and (w["open"], w["low"], w["close"]) == (430.0, 428.0, 440.5)


def test_api_shows_it_when_closed_and_the_page_says_so():
    import app.main as m
    real = m.data_sync.now_ist
    m.data_sync.now_ist = lambda: datetime(2026, 12, 12, 10)       # Saturday
    try:
        with TestClient(app) as cl:
            r = cl.get(f"/api/forming/{KEY}", params={"tf": "1mo"}).json()
            assert r["market_open"] is False and r["candle"]["close"] == 438.0
            assert cl.get(f"/api/forming/{KEY}", params={"tf": "1d"}).json()["candle"] is None
    finally:
        m.data_sync.now_ist = real
    js, html = open("app/web/js/chart.js").read(), open("app/web/chart.html").read()
    assert "market closed, last close" in js and "Running candle" in html
