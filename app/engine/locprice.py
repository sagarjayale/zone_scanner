"""The current price (CMP) that decides the location: which HTF demand and supply are nearest, the curve band, the
market state and the trade side. Zones themselves are only ever marked and tested on closed candles.

In order:
  live     the live price of the last price round (every ~5 s in market hours), if that round is at most 2 minutes old;
  5m       the close of the newest stored 5 minute candle, when it is newer than the caller's closed candle (the
           running candle's last known price: during the day the newest 5 minutes, overnight the day's close);
  close    the close of the caller's own last closed candle (the old way; also when location_price is "close").

Example, SBIN on 9 Dec, Monthly mode (LTF = Day): last daily close 8 Dec 990, live 1000 at 11:40 -> CMP 1000 (live).
At 21:00 after the close: no live round, the newest 5 minute candle closed at 15:30 at 1000 -> CMP 1000 (5m)."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from .. import settings_store
from ..data.resample import close_time
from ..data.sync import load_candles, now_ist

LIVE_MAX_AGE = timedelta(minutes=2)       # an older live price is not "live" any more
SCAN_NOW_SLACK = timedelta(minutes=10)    # a scan run for an earlier moment (tests, catch-up) never takes today's live price


def on(db: Session) -> bool:
    return (settings_store.get(db, "location_price") or "cmp") != "close"


def running_on(db: Session) -> bool:
    return bool(settings_store.get(db, "trend_running_candle"))


# Scans run in worker processes, which have no live prices of their own: the main process hands each scan the
# stock's live price (hint), and it is kept here for that scan only.
HINT: dict[str, tuple[float, datetime]] = {}


def hint(key: str) -> tuple[float, datetime] | None:
    """The live price of one stock and its round time, read in the main process to hand to a scan worker."""
    from .. import live                                   # here: live imports the engine
    price, poll = live.state["prices"].get(key), live.state.get("last_poll")
    if price is None or poll is None or not live.market_open(poll):
        return None
    return float(price), poll


def _live(key: str, now: datetime) -> tuple[float, datetime] | None:
    got = HINT.get(key) or hint(key)
    if got is None:
        return None
    price, poll = got
    real = now_ist()
    if abs(real - now) > SCAN_NOW_SLACK or real - poll > LIVE_MAX_AGE:
        return None
    return float(price), poll


def current(db: Session, key: str, close: float, close_ts: datetime | None, tf: str, now: datetime | None = None) -> dict:
    """The CMP for location. close / close_ts / tf: the caller's own last closed candle (its start time and timeframe).
    Returns {"price", "source": "live" | "5m" | "close", "ts": when that price was true}."""
    done = close_time(close_ts, tf) if close_ts is not None else None
    fallback = {"price": float(close), "source": "close", "ts": done}
    if not on(db):
        return fallback
    now = now or now_ist()
    hit = _live(key, now)
    if hit is not None:
        return {"price": hit[0], "source": "live", "ts": hit[1]}
    five = load_candles(db, key, "5m", last=1)
    if not five.empty:
        ts = five["ts"].iloc[-1].to_pydatetime()
        end = close_time(ts, "5m")
        if (done is None or end > done) and end <= now + timedelta(minutes=5):
            return {"price": float(five["close"].iloc[-1]), "source": "5m", "ts": end}
    return fallback


def running(last_ts: datetime | None, tf: str, at: datetime | None) -> bool:
    """True when a new candle of tf has started by `at`: the last closed one (starting at last_ts) is complete and the
    price at `at` belongs to the next, still running candle."""
    if last_ts is None or at is None:
        return False
    return at > close_time(last_ts, tf)
