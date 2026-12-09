"""The option's own candles for the option paper chart: real Upstox prices of the traded contract.

Where they come from, in order:
  1. candles already saved here (closed candles only, as timeframe "o1m", "o5m" or "o15m");
  2. a contract still trading: Upstox historical candles for the earlier days plus intraday candles for today;
  3. an expired contract: Upstox's expired-contract candles (needs Upstox Plus; without it the chart says so).
They are fetched only when the chart is opened, at most once every REFETCH_S seconds per contract and timeframe,
so the live price round is never slowed. Saved option candles are removed 7 days after the contract's expiry."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import SESSION_CLOSE, SESSION_OPEN
from ..data.sync import load_candles, upsert_candles
from ..models import Candle, OptionPaperTrade

# chart timeframe -> (Upstox unit, interval, expired-contract interval, seconds, saved timeframe name)
TFS = {"1m": ("minutes", 1, "1minute", 60, "o1m"), "5m": ("minutes", 5, "5minute", 300, "o5m"),
       "15m": ("minutes", 15, "15minute", 900, "o15m")}
SAVED_TFS = tuple(v[4] for v in TFS.values())
REFETCH_S = 20             # an open trade's chart asks Upstox again at most this often
MAX_DAYS = {"1m": 7, "5m": 28, "15m": 28}   # calendar days of history shown before the order (Upstox allows a month per call)
_last: dict[tuple, datetime] = {}           # (option key, tf) -> last fetch time
_done: set[tuple] = set()                   # (option key, tf, last day) fully saved: no need to ask again


def window(t: OptionPaperTrade, tf: str, now: datetime) -> tuple[date, date]:
    """The days the chart covers: a little before the order, until the exit (or today)."""
    first = (t.created_at or t.fill_ts or now).date()
    last = (t.exit_ts or now).date()
    if t.expiry:
        last = min(last, date.fromisoformat(t.expiry))
    start = first - timedelta(days=2 if tf == "1m" else 5)
    start = max(start, last - timedelta(days=MAX_DAYS[tf] + (last - first).days))
    return start, last


def _bucket(ts: datetime, sec: int) -> datetime:
    """The start of the candle a time falls in, counted from the session open (09:15)."""
    day_open = datetime.combine(ts.date(), SESSION_OPEN)
    n = int((ts - day_open).total_seconds() // sec)
    return day_open + timedelta(seconds=max(n, 0) * sec)


def _closed(rows: list[dict], sec: int, now: datetime) -> tuple[list[dict], list[dict]]:
    done = [r for r in rows if r["ts"] + timedelta(seconds=sec) <= now]
    forming = [r for r in rows if r["ts"] + timedelta(seconds=sec) > now]
    return done, forming


async def _fetch(client, t: OptionPaperTrade, tf: str, start: date, last: date, now: datetime) -> list[dict]:
    unit, n, exp_interval, _, _ = TFS[tf]
    today = now.date()
    expired = bool(t.expiry) and date.fromisoformat(t.expiry) < today
    rows: list[dict] = []
    if expired:
        cons = await client.expired_option_contracts(t.underlying_key, t.expiry)
        c = next((c for c in cons if c.get("instrument_type") == t.option_type and abs(float(c.get("strike_price") or 0) - float(t.strike)) < 1e-6), None)
        if c is None:
            raise LookupError("Upstox has no expired contract for this strike")
        cur = start
        while cur <= last:
            end = min(cur + timedelta(days=27), last)
            rows += await client.expired_candles(c["instrument_key"], exp_interval, end, cur)
            cur = end + timedelta(days=1)
        return rows
    hist_end = min(last, today - timedelta(days=1))
    cur = start
    while cur <= hist_end:
        end = min(cur + timedelta(days=27), hist_end)
        rows += await client.historical(t.option_key, unit, n, end, cur)
        cur = end + timedelta(days=1)
    if last >= today and today.weekday() < 5 and now.time() >= SESSION_OPEN:
        rows += await client.intraday(t.option_key, unit, n)
    return rows


async def candles(db: Session, client, t: OptionPaperTrade, tf: str, now: datetime) -> dict:
    """The option's candles for the chart. Returns {candles, tf, source, note}; candles carry the forming one last."""
    if tf not in TFS:
        tf = "5m"
    _, _, _, sec, saved_tf = TFS[tf]
    start, last = window(t, tf, now)
    key = t.option_key
    if not key:
        return {"candles": [], "tf": tf, "source": "none", "note": "This order has no option contract."}
    done_key = (key, tf, last)
    live_now = last >= now.date() and t.status in ("pending", "open")
    recent = _last.get((key, tf))
    want = done_key not in _done and (recent is None or (now - recent).total_seconds() >= (REFETCH_S if live_now else 3600))
    note, source, forming = None, "saved", []
    if want and client is not None:
        _last[(key, tf)] = now
        try:
            rows = await _fetch(client, t, tf, start, last, now)
            done, forming = _closed(sorted(rows, key=lambda r: r["ts"]), sec, now)
            upsert_candles(db, key, saved_tf, done)
            source = "upstox"
            if not live_now:
                _done.add(done_key)
        except Exception as exc:                          # no token, no Upstox Plus for an expired contract, or no data
            text = str(exc)
            if t.expiry and date.fromisoformat(t.expiry) < now.date():
                note = "Option candles are not available after expiry without Upstox Plus." + (f" ({text[:80]})" if text else "")
            else:
                note = f"Could not get the option's candles from Upstox: {text[:120]}"
    frame = load_candles(db, key, saved_tf, since=datetime.combine(start, SESSION_OPEN),
                         until=datetime.combine(last, SESSION_CLOSE))
    out = [{"ts": r.ts.to_pydatetime(), "open": r.open, "high": r.high, "low": r.low, "close": r.close,
            "volume": int(r.volume or 0), "oi": int(getattr(r, "oi", 0) or 0)} for r in frame.itertuples()]
    if forming:
        f = forming[-1]
        if not out or f["ts"] > out[-1]["ts"]:
            out.append({**f, "forming": True})
    if not out and note is None:
        note = "Upstox has no candles for this option yet." if source == "upstox" else "No option candles saved yet."
    return {"candles": out, "tf": tf, "seconds": sec, "source": source, "note": note}


def live_bar(bars: list[dict], price: float, ts: datetime, sec: int) -> list[dict]:
    """Fold one live price into the candles: the last candle grows, or a new one starts (what the page does)."""
    start = _bucket(ts, sec)
    if bars and bars[-1]["ts"] == start:
        b = bars[-1]
        b.update(high=max(b["high"], price), low=min(b["low"], price), close=price)
    elif not bars or start > bars[-1]["ts"]:
        bars.append({"ts": start, "open": price, "high": price, "low": price, "close": price, "volume": 0, "forming": True})
    return bars


def prune(db: Session, now: datetime) -> int:
    """Remove the saved candles of contracts that expired more than 7 days ago."""
    old = (now.date() - timedelta(days=7)).isoformat()
    keys = sorted({k for k, in db.execute(select(OptionPaperTrade.option_key).where(OptionPaperTrade.expiry < old,
                                                                                   OptionPaperTrade.option_key.isnot(None))).all()})
    gone = 0
    for i in range(0, len(keys), 200):
        gone += db.execute(delete(Candle).where(Candle.instrument_key.in_(keys[i:i + 200]), Candle.timeframe.in_(SAVED_TFS))).rowcount or 0
    db.commit()
    return gone
