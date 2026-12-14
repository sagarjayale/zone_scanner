"""GTF top-down logic: HTF zones give the location and the curve, the ITF gives the trend, and the LTF
gives the execution zone. Pure functions on zone-like objects and arrays, shared by the live scan and the backtest."""
from datetime import datetime

import numpy as np

from ..config import MODES
from .lifecycle import ACTIVE, counted_tests
from .score import entry_kind, htf_score, ltf_score, parts


def usable_htf(zones: list, th: dict) -> list:
    """The HTF zones that can mark the curve: active, scored at least min_htf_score and, with htf_zone_pick "fresh"
    (the default), never come back to."""
    floor = float(th.get("min_htf_score") or 0)
    fresh_only = (th.get("htf_zone_pick") or "fresh") == "fresh"
    return [z for z in zones if z.status in ACTIVE and htf_score(z, th)[0] >= floor and not (fresh_only and int(z.touches or 0) > 0)]


def nearest_zones(zones: list, cmp: float, th: dict):
    """Nearest HTF demand below price and supply above it. Price inside a zone still counts
    (demand while price is above its distal line, supply while price is below its distal line).
    With htf_zone_pick "fresh" (the default, GTF PDF page 31) only zones that price has never come back to count:
    a zone with any test is skipped and the next untested one further away is used. A candle that is still forming
    has not been counted as a test yet, so a zone stays usable during the HTF candle that first reaches it."""
    floor = float(th.get("min_htf_score") or 0)
    fresh_only = (th.get("htf_zone_pick") or "fresh") == "fresh"
    ok = [z for z in zones if z.status in ACTIVE and htf_score(z, th)[0] >= floor and not (fresh_only and int(z.touches or 0) > 0)]
    demand = [z for z in ok if z.side == "demand" and cmp > z.distal]
    supply = [z for z in ok if z.side == "supply" and cmp < z.distal]
    return (max(demand, key=lambda z: z.proximal) if demand else None,
            min(supply, key=lambda z: z.proximal) if supply else None)


def curve(cmp: float, nd, ns) -> str:
    """Where price sits between the nearest HTF demand and supply, in five bands."""
    if not nd or not ns or ns.proximal <= nd.proximal:
        return "UNKNOWN"
    d, s = nd.proximal, ns.proximal
    third = (s - d) / 3
    if cmp <= d:
        return "VERY LOW"
    if cmp <= d + third:
        return "LOW"
    if cmp <= d + 2 * third:
        return "EQUILIBRIUM"
    return "HIGH" if cmp < s else "VERY HIGH"


def _after(z, ts) -> np.ndarray | None:
    """True for each candle that closed after zone z was formed (its leg-out candle); None when the times are unknown."""
    made = getattr(z, "created_ts", None)
    if ts is None or made is None:
        return None
    return np.array([t > made for t in ts], dtype=bool)


def htf_trend(closes: np.ndarray, nd, ns, ts=None) -> str:
    """Zone breaks in the last 20 HTF closes: two or more closes above the supply's distal line (its top), made after
    that supply formed, is an uptrend; two or more below the demand's distal line (its bottom), after that demand
    formed, is a downtrend. ts: the time of each close (same length as closes); closes from before a zone was formed
    never count against it. Without ts every close counts (still beyond the distal line)."""
    closes = np.asarray(closes, dtype=float)
    last = closes[-20:]
    last_ts = None if ts is None else list(ts)[-20:]
    for z, word, beyond in ((ns, "UPTREND", lambda x, line: x > line), (nd, "DOWNTREND", lambda x, line: x < line)):
        if z is None:
            continue
        hit = beyond(last, float(z.distal))
        after = _after(z, last_ts)
        if after is not None and len(after) == len(hit):
            hit = hit & after
        if int(np.sum(hit)) >= 2:
            return word
    return "SIDEWAYS"


def avg_move(closes: np.ndarray, n: int = 14) -> float:
    """Average move per candle: the mean of the last n close-to-close changes, a close-only stand-in for the ATR."""
    if len(closes) < 2:
        return 0.0
    return float(np.mean(np.abs(np.diff(closes[-(n + 1):]))))


def itf_trend(closes: np.ndarray, th: dict | None = None) -> dict:
    """Slope of the 50 SMA over 7 bars. With fewer bars a shorter SMA is used, and with under 20 the raw 7-bar slope.

    The slope must pass a threshold to count as up or down:
    - rule "pct" (the default, scanner.py): itf_slope_pct (0.05) % of price; 10 times that with a shorter SMA and
      40 times with the raw slope, as scanner.py widens it.
    - rule "atr": itf_atr_mult times the average move per candle of the last 14 candles; 5 times that with a shorter
      SMA and 15 times with the raw slope. It follows how much each stock moves on each timeframe."""
    n = len(closes)
    if n < 7:
        return {"trend": "SIDEWAYS", "reason": f"only {n} candles (7 needed)"}
    th = th or {}
    rule = th.get("itf_rule") or "pct"
    price = float(closes[-1])
    if rule == "atr":
        unit, widen = float(th.get("itf_atr_mult") or 0.1) * avg_move(closes), (1, 5, 15)
    else:
        unit, widen = price * float(th.get("itf_slope_pct") or 0.05) / 100.0, (1, 10, 40)
    if n >= 57:
        sma = np.convolve(closes[-57:], np.ones(50) / 50, mode="valid")
        slope, limit, why = float(sma[-1] - sma[0]), unit * widen[0], "50 SMA slope over 7 bars"
    elif n >= 20:
        period = min(n - 7, 50)
        sma = np.convolve(closes[-(period + 7):], np.ones(period) / period, mode="valid")
        slope, limit, why = float(sma[-1] - sma[0]), unit * widen[1], f"{period} SMA slope over 7 bars ({n} candles)"
    else:
        slope, limit, why = float(closes[-1] - closes[-7]), unit * widen[2], f"price slope over 7 bars ({n} candles)"
    return {"trend": "UP" if slope > limit else "DOWN" if slope < -limit else "SIDEWAYS",
            "reason": f"{why} = {slope:.4f}, needs more than {limit:.4f} ({'ATR rule' if rule == 'atr' else 'percent rule'})"}


def direction_filter(band: str, itf: str, rule: str = "location") -> str:
    """Curve and ITF trend to a trade side.

    location (the default): location beats trend. At or near the HTF demand (very low, low) is always a buy and at or
    near the HTF supply (high, very high) is always a sell, whatever the ITF says. Only in equilibrium does the ITF
    decide: up buys, down sells, sideways is no trade.

    trend (the earlier rule): the ITF decides. Up buys unless price is already at or above supply; down sells unless
    it is already at or below demand; sideways is no trade."""
    if rule == "trend":
        if itf == "UP" and band in ("VERY LOW", "LOW", "EQUILIBRIUM", "HIGH"):
            return "BUY"
        if itf == "DOWN" and band in ("VERY HIGH", "HIGH", "EQUILIBRIUM", "LOW"):
            return "SELL"
        return "NONE"
    if band in ("VERY LOW", "LOW"):
        return "BUY"
    if band in ("HIGH", "VERY HIGH"):
        return "SELL"
    if band == "EQUILIBRIUM":
        return "BUY" if itf == "UP" else "SELL" if itf == "DOWN" else "NONE"
    return "NONE"


def context(htf_zones: list, htf_closes: np.ndarray, itf_closes: np.ndarray, cmp: float, th: dict,
            running: tuple[bool, bool] = (False, False), htf_ts=None) -> dict:
    """Everything the HTF and ITF say at this price: market state, curve, both trends and the trade side.
    running (htf, itf): that timeframe's candle is still running at this price. With trend_running_candle on, the
    running candle counts in the trend with the price as its close: the last 19 closed HTF candles + the running one
    for the HTF trend, and the closed ITF candles + the running one for the 50 SMA slope. Zones never see it.
    htf_ts: the time of each HTF close, so the HTF trend counts only closes made after each zone formed."""
    if htf_ts is not None:
        htf_ts = list(htf_ts)
        if len(htf_ts) != len(htf_closes):
            htf_ts = None
    if th.get("trend_running_candle"):
        if running[0] and len(htf_closes):
            htf_closes = np.append(np.asarray(htf_closes, dtype=float)[-19:], float(cmp))
            if htf_ts is not None:          # the running candle is the newest: after every zone
                htf_ts = htf_ts[-19:] + [datetime.max]
        if running[1] and len(itf_closes):
            itf_closes = np.append(np.asarray(itf_closes, dtype=float), float(cmp))
    nd, ns = nearest_zones(htf_zones, cmp, th)
    band = curve(cmp, nd, ns)
    rule = th.get("direction_rule") or "location"
    h_trend = htf_trend(htf_closes, nd, ns, htf_ts) if len(htf_closes) else "SIDEWAYS"
    itf = itf_trend(itf_closes, th)
    if nd and ns:
        state, side = "NORMAL", direction_filter(band, itf["trend"], rule)
    elif nd:       # every supply above has been used up: price is expanding higher
        state, band = "BULLISH_EXPANSION", "EXPANSION"
        side = "BUY" if h_trend in ("UPTREND", "SIDEWAYS") and itf["trend"] == "UP" else "NONE"
    elif ns:
        state, band = "BEARISH_EXPANSION", "EXPANSION"
        side = "SELL" if h_trend in ("DOWNTREND", "SIDEWAYS") and itf["trend"] == "DOWN" else "NONE"
    else:
        state, side = "NO_ZONES", "NONE"
    return {"market_state": state, "curve": band, "htf_trend": h_trend, "itf_trend": itf["trend"], "itf_reason": itf["reason"],
            "rule": rule, "side": side, "demand": nd, "supply": ns, "htf_zone": nd if side == "BUY" else ns if side == "SELL" else None}


def ltf_ok(z) -> bool:
    """An execution zone needs an explosive leg-in and a reversal pattern (drop-base-rally or rally-base-drop)."""
    return bool(z.legin_explosive) and z.pattern in ("DBR", "RBD")


def next_htf(mode: str) -> str | None:
    """The timeframe one step above a mode's HTF: the next mode's HTF (4HR -> 1d, DAILY -> 1w), None for the top one."""
    names = list(MODES)
    k = names.index(mode) if mode in names else -1
    return MODES[names[k + 1]][0] if 0 <= k < len(names) - 1 else None


def strong_legout(z, th: dict) -> bool:
    """Price left the zone with a gap or two exciting candles (strength 2 of the trade score)."""
    return parts(z, th)["strength"] >= 2


def stop_pct(z) -> float:
    """Distance from the proximal line (the entry of type 1) to the distal line (the stop), as a % of the entry."""
    return abs(float(z.proximal) - float(z.distal)) / abs(float(z.proximal)) * 100.0 if z.proximal else 0.0


def reaction_of(z, zones: list, th: dict):
    """GTF PDF p.35-36, credibility: the earlier zone of the same side whose reaction this zone formed in (the two
    overlap: this zone's base sits on the earlier zone), or None when the zone is authentic. A zone whose leg-out is
    strong is tradeable all the same, so it returns None too."""
    if strong_legout(z, th):
        return None
    lo, hi = sorted((float(z.proximal), float(z.distal)))
    for o in zones:
        if o is z or o.side != z.side or o.created_ts is None or z.created_ts is None or o.created_ts >= z.created_ts:
            continue
        o_lo, o_hi = sorted((float(o.proximal), float(o.distal)))
        if lo <= o_hi and o_lo <= hi:
            return o
    return None


def blocked_above(z, above: list, th: dict):
    """GTF PDF p.30: the fresh opposite zone one timeframe above the HTF that lies between the entry (the proximal
    line) and the target, or None. Buying at demand right under a higher supply usually ends at the stop."""
    entry, stop = float(z.proximal), float(z.distal)
    target = entry + (1 if z.side == "demand" else -1) * float(th.get("target_rr") or 2) * abs(entry - stop)
    for o in above:
        if z.side == "demand" and o.side == "supply" and o.proximal < target and o.distal > entry:
            return o
        if z.side == "supply" and o.side == "demand" and o.proximal > target and o.distal < entry:
            return o
    return None


def not_traded(z, ltf_zones: list, ctx: dict, th: dict) -> str | None:
    """Why an execution zone is left out by the trade filters of the Settings page (all off by default), or None:
    base candle limits, minimum stop distance, reaction zones (GTF PDF p.35-36), next HTF zone in the way (p.30)."""
    why = base_count_off(z, th)
    least = float(th.get("min_stop_pct") or 0)
    if not why and least > 0 and stop_pct(z) < least:
        why = f"zone too thin: stop {stop_pct(z):.2f}% away, minimum {least:g}%"
    if not why and th.get("skip_reaction_zones"):
        o = reaction_of(z, ltf_zones, th)
        if o is not None:
            why = (f"formed in the reaction of the earlier {o.side} zone {o.proximal:g} to {o.distal:g} and its leg-out is not "
                   "strong (GTF credibility)")
    if not why and th.get("check_next_htf") and ctx.get("above"):
        o = blocked_above(z, ctx["above"], th)
        if o is not None:
            why = f"a fresh {ctx.get('above_tf') or 'higher'} {o.side} zone {o.proximal:g} to {o.distal:g} lies between the entry and the target (GTF caution)"
    return why


def base_count_off(z, th: dict) -> str | None:
    """Why an execution zone is not traded under the minimum and maximum base candles settings (ltf_min_bases,
    ltf_max_bases), or None. Both are off at 0. They choose which LTF zones are traded; they never change how zones
    are found, tested or scored, and HTF zones are never filtered by them."""
    n = int(z.base_count or 0)
    least, most = int(th.get("ltf_min_bases") or 0), int(th.get("ltf_max_bases") or 0)
    if least > 0 and n < least:
        return f"{n} base candle{'s' if n != 1 else ''}, minimum {least}"
    if most > 0 and n > most:
        return f"{n} base candles, maximum {most}"
    return None


def candidates(ltf_zones: list, ctx: dict, cmp: float, ema, th: dict, skipped: list | None = None) -> list[tuple]:
    """Execution zones for the trade side, lying between price and the HTF zone. Returns (zone, score, label), best first.
    Zones left out by the trade filters (not_traded) go to `skipped` as (zone, reason)."""
    hz, side = ctx["htf_zone"], ctx["side"]
    if hz is None or side == "NONE":
        return []
    buffer = abs(hz.proximal - hz.distal) * th["htf_buffer_pct"] / 100.0
    lo, hi = (hz.distal - buffer, cmp) if side == "BUY" else (cmp, hz.distal + buffer)
    want = "demand" if side == "BUY" else "supply"
    out = []
    for z in ltf_zones:
        if z.side != want or z.status not in ACTIVE or not ltf_ok(z):
            continue
        # Between the HTF zone and the price. A zone the price is inside right now still counts: that is "touching now".
        placed = (lo <= z.proximal and z.distal <= cmp) if side == "BUY" else (z.proximal <= hi and z.distal >= cmp)
        if not placed:
            continue
        if abs(cmp - z.proximal) / cmp * 100 > th["ltf_max_gap_pct"]:
            continue
        why = not_traded(z, ltf_zones, ctx, th)
        if why:
            if skipped is not None:
                skipped.append((z, why))
            continue
        total, label = ltf_score(z, ema, th)
        if total > 0:
            out.append((z, total, label))
    return sorted(out, key=lambda r: -r[1])


def zone_state(z, candles_since: int, low: float, high: float, close: float, th: dict) -> str:
    demand = z.side == "demand"
    touching = (low <= z.proximal and close >= z.distal) if demand else (high >= z.proximal and close <= z.distal)
    if touching:
        return "TOUCHING_NOW"
    if candles_since <= 1:
        return "JUST_FORMED"
    reach = th["approach_pct"] / 100.0
    near = (z.proximal < close <= z.proximal * (1 + reach)) if demand else (z.proximal * (1 - reach) <= close < z.proximal)
    return "APPROACHING" if near else "ACTIVE"


def entry_plans(z, th: dict, touching: bool = False) -> dict:
    """The three GTF entry types as they stand for one execution zone, for the test that is going on or the next one.

    type 1: a limit at the proximal line, set and forget. Filled as soon as price comes back to the zone.
    type 2: one candle closes inside the zone and the next opens inside it. Entry at that open.
    type 3: one candle closes inside the zone and the next closes back beyond the proximal line. Entry at that close.
    The stop loss is the distal line and the target is `target_rr` times entry to stop loss, for all three."""
    sign = 1 if z.side == "demand" else -1
    rr, stop = float(th["target_rr"]), float(z.distal)
    testing, armed = bool(z.in_visit), bool(z.inside_armed)

    def plan(kind: str, entry: float | None, triggered: bool, note: str, ts=None) -> dict:
        target = None if entry is None else round(entry + sign * rr * abs(entry - stop), 2)
        return {"entry_type": kind, "entry": None if entry is None else round(entry, 2), "stoploss": round(stop, 2), "target": target,
                "rr": rr, "triggered": triggered, "note": note, "ts": ts.isoformat() if hasattr(ts, "isoformat") else ts}

    hit = testing or touching
    one = plan("TYPE_1", float(z.proximal), hit, "Limit at the proximal line: price has reached the zone" if hit
               else "Limit at the proximal line: waiting for price to come back to the zone")
    waits = "A candle has closed inside the zone: " if armed else "Waiting for a candle to close inside the zone, then "
    two = (plan("TYPE_2", float(z.t2_entry), True, "A candle closed inside the zone and the next opened inside it: entry at that open", z.t2_ts)
           if testing and z.t2_entry is not None else plan("TYPE_2", None, False, waits + "the next candle must open inside it"))
    three = (plan("TYPE_3", float(z.t3_entry), True, "A candle closed inside the zone and the next closed back out of it: entry at that close", z.t3_ts)
             if testing and z.t3_entry is not None else plan("TYPE_3", None, False, waits + "the next candle must close back out of it"))
    return {"type1": one, "type2": two, "type3": three}


PLAN_KEY = {"TYPE_1": "type1", "TYPE_2": "type2", "TYPE_3": "type3"}


def primary_plan(plans: dict, total: float, th: dict) -> dict | None:
    """The entry the trade score takes, or None when the score is below 5."""
    kind = entry_kind(total, th)
    return plans[PLAN_KEY[kind]] if kind else None


def zone_brief(z, th: dict) -> dict | None:
    if z is None:
        return None
    total, label = htf_score(z, th)
    return {"zone_id": getattr(z, "id", None), "side": z.side, "proximal": z.proximal, "distal": z.distal, "pattern": z.pattern,
            "bases": z.base_count, "wick_tests": counted_tests(z, th), "testing": bool(z.in_visit), "has_gap": bool(z.has_gap), "score": total, "label": label}