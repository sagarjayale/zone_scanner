"""The running candle (still forming) on any timeframe, for drawing on the chart only.

Market open: built from what is already stored plus the live price: the closed 5 minute candles of the period so far
(and, for a week or longer, the closed daily candles of the period before today), then the live price stretches its
high or low and sets its close.
Market closed (evening, weekend, holiday): the period of the last trading day, when it is not finished and stored yet
(on a Saturday: the month, quarter, half year and year; the day and week are finished), built the same way from the
stored candles; its close is the last close.
Nothing is downloaded and nothing is stored. The scan never sees it: zones are found and tested on closed candles only."""
from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy.orm import Session

from ..config import SESSION_CLOSE, SESSION_OPEN, TF_MINUTES
from .resample import _period_start
from ..models import Candle
from .sync import load_candles


def period_start(now: datetime, tf: str, fiscal: bool = False) -> datetime | None:
    """Start of the period of timeframe tf that contains `now` (session time, IST). None outside the session."""
    open_dt, close_dt = datetime.combine(now.date(), SESSION_OPEN), datetime.combine(now.date(), SESSION_CLOSE)
    if not (open_dt <= now < close_dt):
        return None
    return _start(now, tf, fiscal)


def _start(now: datetime, tf: str, fiscal: bool) -> datetime:
    open_dt = datetime.combine(now.date(), SESSION_OPEN)
    if tf in TF_MINUTES:
        m = TF_MINUTES[tf]
        return open_dt + timedelta(minutes=((now - open_dt).seconds // 60) // m * m)
    if tf == "1d":
        return datetime.combine(now.date(), datetime.min.time())
    return _period_start(pd.Series([pd.Timestamp(now)]), tf, fiscal).iloc[0].to_pydatetime()


def _newest(db: Session, key: str, tf: str) -> datetime | None:
    df = load_candles(db, key, tf, last=1)
    return None if df.empty else df["ts"].iloc[-1].to_pydatetime()


def closed_candle(db: Session, key: str, tf: str, fiscal: bool = False) -> dict | None:
    """Market closed: the running candle of the period that holds the last trading day, or None when that period is
    finished and stored (or nothing is stored). Its close is the last close."""
    last5, lastd = _newest(db, key, "5m"), _newest(db, key, "1d")
    if last5 is None and lastd is None:
        return None
    if tf in TF_MINUTES:
        if last5 is None:
            return None
        start = _start(last5, tf, fiscal)
    else:
        day = max(d.date() for d in (last5, lastd) if d is not None)
        start = _start(datetime.combine(day, SESSION_OPEN), tf, fiscal)
    if db.get(Candle, (key, tf, start)) is not None:
        return None                                   # finished and stored: nothing is running
    parts = []
    if tf not in TF_MINUTES and tf != "1d":           # week and longer: the stored days of the period
        days = load_candles(db, key, "1d", since=start)
        if not days.empty:
            parts.append(days)
    covered = lastd.date() if (lastd is not None and tf not in TF_MINUTES and tf != "1d") else None
    since = start if covered is None else max(start, datetime.combine(covered + timedelta(days=1), datetime.min.time()))
    five = load_candles(db, key, "5m", since=since)   # 5-minute candles of days with no daily candle yet
    if not five.empty:
        parts.append(five)
    rows = pd.concat(parts).sort_values("ts") if parts else pd.DataFrame()
    if rows.empty:
        return None
    return {"ts": start.isoformat(), "open": float(rows["open"].iloc[0]), "high": float(rows["high"].max()),
            "low": float(rows["low"].min()), "close": float(rows["close"].iloc[-1]), "forming": True, "market_open": False}


def candle(db: Session, key: str, tf: str, price: float | None, now: datetime, fiscal: bool = False,
           market_open: bool = True) -> dict | None:
    """The running candle of tf at `now`, or None. market_open=False: the closed-market candle (closed_candle)."""
    start = period_start(now, tf, fiscal) if market_open else None
    if start is None:
        return closed_candle(db, key, tf, fiscal)
    today = datetime.combine(now.date(), SESSION_OPEN)
    parts = []
    if tf not in TF_MINUTES and tf != "1d":           # week and longer: the closed days of the period before today
        days = load_candles(db, key, "1d", since=start, until=today - timedelta(seconds=1))
        if not days.empty:
            parts.append(days)
    five = load_candles(db, key, "5m", since=max(start, today))
    if not five.empty:
        parts.append(five[five["ts"] < pd.Timestamp(now)])
    rows = pd.concat(parts) if parts else pd.DataFrame()
    if rows.empty and price is None:
        return None
    o = float(rows["open"].iloc[0]) if not rows.empty else float(price)
    h = float(rows["high"].max()) if not rows.empty else float(price)
    l = float(rows["low"].min()) if not rows.empty else float(price)
    c = float(rows["close"].iloc[-1]) if not rows.empty else float(price)
    if price is not None:
        h, l, c = max(h, float(price)), min(l, float(price)), float(price)
    return {"ts": start.isoformat(), "open": o, "high": h, "low": l, "close": c, "forming": True, "market_open": True}
