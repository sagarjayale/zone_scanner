"""The location recheck: every 5 minutes in market hours, each stock's saved result of every mode is checked against
its live price (CMP). Only plain number comparisons on what was saved, so 500 stocks x 10 modes is quick. A stock is
replanned (its LTF rescanned and its plans and results rebuilt at the CMP) when, for a mode:

  - the CMP has gone past the distal line of the HTF demand or supply in use (that zone no longer counts);
  - the CMP is in another curve band than the saved one, by more than EDGE of a band (no flip-flop at an edge);
  - the mode's LTF candle is a day or longer and its result is over an hour old (the running HTF / ITF candle in the
    trends, and the CMP, are brought up to date: these modes otherwise only replan once a day, week or month).

Replanning never closes an open position: only its stop, target, lock or expiry do. A pending order whose plan is
withdrawn (the side changed) is cancelled by the paper module with the reason."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import MODES
from ..models import ModeResult
from .gtf import curve

EDGE = 0.10                       # of one third of the curve
LONG_LTF = ("1d", "1w", "1mo")    # modes whose LTF candle lasts a day or longer
TREND_REFRESH = timedelta(minutes=60)
MAX_PER_ROUND = 60                # stocks replanned per recheck; the rest the next time


def band(price: float, demand: float, supply: float) -> str:
    return curve(price, SimpleNamespace(proximal=demand), SimpleNamespace(proximal=supply))


def why_changed(data: dict, mode: str, price: float, saved_at: datetime | None, now: datetime) -> str | None:
    """Why a saved result no longer fits the CMP, or None."""
    d, s = data.get("demand_zone"), data.get("supply_zone")
    if d and price <= float(d["distal"]):
        return f"price {price:g} is past the HTF demand {d['proximal']:g}-{d['distal']:g}"
    if s and price >= float(s["distal"]):
        return f"price {price:g} is past the HTF supply {s['proximal']:g}-{s['distal']:g}"
    old = data.get("curve")
    if data.get("market_state") == "NORMAL" and d and s and float(s["proximal"]) > float(d["proximal"]) and old:
        buf = EDGE * (float(s["proximal"]) - float(d["proximal"])) / 3
        near = {band(p, float(d["proximal"]), float(s["proximal"])) for p in (price - buf, price, price + buf)}
        if old not in near:
            return f"price {price:g} moved from {old} to {band(price, float(d['proximal']), float(s['proximal']))}"
    if MODES[mode][2] in LONG_LTF and (saved_at is None or now - saved_at >= TREND_REFRESH):
        return "hourly refresh of the running candle and the CMP"
    return None


def find(db: Session, prices: dict, now: datetime) -> list[tuple[str, list[str], list[str]]]:
    """(stock, LTF timeframes to replan, reasons) for every stock whose saved results no longer fit its CMP.
    Location changes first, then the hourly refreshes; at most MAX_PER_ROUND stocks."""
    urgent, routine = {}, {}
    rows = db.scalars(select(ModeResult).where(ModeResult.instrument_key.in_(list(prices)))).all() if prices else []
    for r in rows:
        price, data = prices.get(r.instrument_key), r.data or {}
        if price is None or r.mode not in MODES or not data:
            continue
        why = why_changed(data, r.mode, float(price), r.updated_at, now)
        if why is None:
            continue
        bucket = routine if why.startswith("hourly") else urgent
        tfs, reasons = bucket.setdefault(r.instrument_key, (set(), []))
        tfs.add(MODES[r.mode][2])
        reasons.append(f"{r.mode}: {why}")
    out = [(k, sorted(t), w) for k, (t, w) in urgent.items()]
    out += [(k, sorted(t), w) for k, (t, w) in routine.items() if k not in urgent]
    return out[:MAX_PER_ROUND]
