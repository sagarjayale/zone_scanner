"""Scheduled jobs (IST, Monday to Friday). Each job does what the matching API does, so anything
the schedule does can also be run by hand. A job that fails is recorded and never stops the app."""
import asyncio
import logging
from datetime import datetime, time, timedelta

from sqlalchemy import delete

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import live, settings_store, status
from ..data import sync as data_sync
from ..db import SessionLocal
from ..engine import scanner
from ..alerts import telegram
from ..models import Instrument, Rejection, SyncState
from ..options import chain as options
from ..sim import optionpaper, paper
from . import scanpool
from .runner import JobStopped, run_job, stop_requested

log = logging.getLogger(__name__)


def _universe(db) -> list[str]:
    return list(settings_store.get(db, "universe") or [])


def tick_size_rupees(value) -> float | None:
    """Upstox's instrument file gives the NSE tick size in paise (5.0 = 0.05 rupee). A value below 1 is taken to be in
    rupees already. None when it is missing or not a number."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return round(v / 100.0, 4) if v >= 1 else v


tick_rupees = tick_size_rupees


async def store_instruments(db, client) -> int:
    items = await client.instruments("NSE")
    keep = [i for i in items if i.get("segment") in ("NSE_EQ", "NSE_INDEX", "NSE_FO")]
    db.query(Instrument).delete()
    for n, i in enumerate(keep, 1):
        exp = i.get("expiry")
        db.add(Instrument(instrument_key=i["instrument_key"], symbol=i.get("trading_symbol", ""), name=i.get("name"),
                          segment=i.get("segment"), instrument_type=i.get("instrument_type"), lot_size=i.get("lot_size"),
                          strike=i.get("strike_price"), expiry=datetime.fromtimestamp(exp / 1000) if exp else None,
                          underlying_key=i.get("underlying_key"), tick_size=tick_rupees(i.get("tick_size"))))
        if n % 5000 == 0:
            db.flush()
    db.commit()
    return len(keep)


async def morning_prep(client):
    async def work(db, report):
        await client.profile()   # raises if the token is missing or expired
        report(f"token valid, {await store_instruments(db, client)} instruments stored")
    return await run_job("morning prep", work)


# ---- big stock lists (Nifty 200, Nifty 500, F&O stocks)
BIG_ADD = 20                  # more new stocks than this, added in market hours, download after the close
CALLS_PER_NEW_STOCK = 25      # about: 5 min (180 days), 30 min (from 2022) and daily (from 2000) for one new stock
CANDLE_CALLS_PER_30M = 950    # the app's own cap on Upstox candle calls (UpstoxClient throttle)
NEAR_ZONE_R = 1.0             # smart sync: a watched setup counts as active when the price is within this many R of its entry


def fno_first(db, keys: list[str]) -> list[str]:
    """Stocks with options first (they can also be traded in Option paper), each group in the order given."""
    from sqlalchemy import select
    fno = set(db.scalars(select(Instrument.underlying_key).where(Instrument.segment == "NSE_FO", Instrument.instrument_type.in_(("CE", "PE")),
                                                                       Instrument.underlying_key.in_(keys)).distinct())) if keys else set()
    return [k for k in keys if k in fno] + [k for k in keys if k not in fno]


async def download_new(client, keys: list[str], report) -> None:
    """Download and scan stocks added to the list (never ready yet): F&O stocks first, a few at a time, under the throttle."""
    await each_instrument(keys, lambda key: prepare(client, key), report, "new instruments ready")


def active_keys(db, keys: list[str], now: datetime) -> list[str]:
    """Smart sync: the stocks whose 5-minute candles matter during market hours. Indices, anything with a paper order
    or position (shares or options), and watched setups whose price is within NEAR_ZONE_R R of the entry (or has no price yet)."""
    from sqlalchemy import select
    from ..models import OptionPaperTrade
    held = {o.instrument_key for o in paper.live_orders(db)} | {t.instrument_key for t in paper.open_trades(db) if t.kind != "option"}
    held |= set(db.scalars(select(OptionPaperTrade.underlying_key).where(OptionPaperTrade.status.in_(("pending", "open")))))
    prices = live.state["prices"]
    near = set()
    for z, p in live.watch_rows(db):
        price, risk = prices.get(z.instrument_key), abs((p.entry or 0) - (p.stop or 0))
        if price is None or not risk or abs(price - p.entry) <= NEAR_ZONE_R * risk:
            near.add(z.instrument_key)
    return [k for k in keys if "_INDEX|" in k or k in held or k in near]


def smart_sync_on(db, keys: list[str]) -> bool:
    above = int(settings_store.get(db, "smart_sync_above") or 0)
    return bool(above) and len(keys) > above


SYNC_AT_ONCE = 4     # instruments downloaded side by side; the Upstox throttle still caps the request rate


async def each_instrument(keys: list[str], one, report, label: str = "instruments") -> None:
    """Run `one(key)` for every instrument, a few at a time. One failing instrument does not stop the others;
    the first error is raised at the end so the job is recorded as failed."""
    gate, done, errors = asyncio.Semaphore(SYNC_AT_ONCE), 0, []

    async def guarded(key):
        nonlocal done
        async with gate:
            if stop_requested():           # the job was asked to stop: the instruments not started are skipped
                return
            try:
                await one(key)
            except Exception as exc:
                errors.append(f"{key}: {type(exc).__name__}: {exc}")
            done += 1
            report(f"{done} of {len(keys)} {label}" + (f", {len(errors)} failed" if errors else ""))
    await asyncio.gather(*(guarded(k) for k in keys))
    if stop_requested():
        report(f"stopped on request after {done} of {len(keys)} {label}")
        raise JobStopped()
    if errors:
        raise RuntimeError(f"{len(errors)} of {len(keys)} failed. First: {errors[0]}")


async def prepare(client, key: str, timeframes: list[str] | None = None, repair: bool = False, retry_if_late: bool = False,
                  now: datetime | None = None, force: bool = True, download: bool = True, full: bool = False,
                  daily_from_5m: bool = False) -> None:
    """Take one instrument through download, scan and results, and mark it ready. An instrument that was ready
    before stays visible on the pages while it is being updated; a new one appears when this finishes."""
    def note(state: str, detail: str | None = None):
        with SessionLocal() as d:
            status.mark(d, key, state, detail)
    try:
        if download:
            note("downloading")
            with SessionLocal() as d:      # each instrument has its own session, so several can run side by side
                await data_sync.sync_symbol(d, client, key, timeframes, full=full, repair_days=30 if repair else 0, now=now)
                if retry_if_late and data_sync.needs_sync(d, key, now):
                    await asyncio.sleep(20)   # Upstox publishes an intraday candle a little after the bar ends
                    await data_sync.sync_symbol(d, client, key, timeframes, now=now)
        if daily_from_5m:                     # end of day: today's daily candle from the 5-minute candles (official later)
            def build():
                with SessionLocal() as d:
                    return data_sync.build_today_daily(d, key, now or data_sync.now_ist())
            await asyncio.to_thread(build)
        note("scanning")
        await scanpool.scan(key, force, now)      # CPU work: in a worker process (MySQL) or a thread, never on the main loop
        note("ready")
    except Exception as exc:
        note("failed", f"{type(exc).__name__}: {exc}")
        raise
    await live.hub.broadcast({"type": "ready", "instrument_key": key})   # the pages add this instrument without a reload


async def sync_and_scan(client, job_type: str, timeframes: list[str] | None = None, repair: bool = False,
                        retry_if_late: bool = False, now: datetime | None = None, force: bool = True, smart: bool = False,
                        daily_from_5m: bool = False):
    """Sync every instrument in the stock list, scan it, then tell the pages.
    force=False scans only the timeframes that received a new candle (the five-minute job).
    daily_from_5m (the end-of-day job): today's daily candle is built from the 5-minute candles before the scan,
    marked official close pending; the evening daily job replaces it with Upstox's daily candle."""
    paper_events: list[dict] = []

    async def work(db, report):
        held = {o.instrument_key for o in paper.live_orders(db)} | {t.instrument_key for t in paper.open_trades(db) if t.kind != "option"}
        keys = _universe(db) + sorted(held - set(_universe(db)))   # anything held on paper is kept in step too
        if smart and smart_sync_on(db, _universe(db)):
            ready = set(status.ready_keys(db, keys))         # new stocks download after the close, not in the 5-minute job
            every = keys
            keys = [k for k in active_keys(db, keys, now or data_sync.now_ist()) if k in ready or k in held]
            report(f"smart sync: {len(keys)} active of {len(every)}")

        async def one(key: str):
            await prepare(client, key, timeframes, repair, retry_if_late, now, force, daily_from_5m=daily_from_5m)

            def candles_check():
                with SessionLocal() as d:
                    return paper.on_candles(d, key)
            events = await asyncio.to_thread(candles_check)
            for e in events:                    # shown at once, not when the whole job ends
                paper_events.append(e)
                await live.hub.broadcast(e)
                telegram.notify(telegram.paper_text(e))
        await each_instrument(keys, one, report)
        live.state["last_scan"] = now or data_sync.now_ist()
        auto = await auto_after_scan(now)
        if auto and auto["placed"]:
            report(f"{len(keys)} instruments, {len(auto['placed'])} paper orders placed (market closed)")
        opt = await option_auto_after_scan(client, now)
        if opt and opt["placed"]:
            report(f"{len(keys)} instruments, {len(opt['placed'])} option paper orders placed (market closed)")
    job_id = await run_job(job_type, work)
    await live.hub.broadcast({"type": "scan", "time": (now or data_sync.now_ist()).isoformat(timespec="seconds")})
    return job_id


def closed_note(now: datetime) -> str:
    return f"placed while the market was closed, from the scan of {now:%a %d %b %H:%M}"


async def auto_after_scan(now: datetime | None = None) -> dict | None:
    """After a scan while the market is closed: if automatic orders and "also when the market is closed" are both on,
    place orders for the setups the scan found (from the saved scan). They fill from the open, with live prices.
    During market hours the live price loop places automatic orders, so nothing happens here."""
    now = now or data_sync.now_ist()
    if live.market_open(now):
        return None

    def work() -> dict | None:
        with SessionLocal() as db:
            if not (settings_store.get(db, "paper_auto") and settings_store.get(db, "paper_auto_closed")):
                return None
            return paper.auto_run(db, live.watch_rows(db), now, closed_note(now))
    out = await asyncio.to_thread(work)
    if out and out["placed"]:
        await live.hub.broadcast({"type": "paper", "event": "order placed"})
        for o in out["placed"]:
            telegram.notify(f"Paper order placed (market closed): {o['instrument_key'].split('|')[-1]} "
                            f"{'buy' if o['side'] == 'demand' else 'sell'} limit {o['entry']:.2f}, stop {o['stop']:.2f}, target {o['target']:.2f}")
    return out


async def option_auto_after_scan(client, now: datetime | None = None) -> dict | None:
    """The same for option paper: with automatic option orders and "also when the market is closed" on, choose the
    option for each setup from the last option chain prices and place it as pending. It buys from the open, when the
    stock reaches the entry, at the live premium."""
    now = now or data_sync.now_ist()
    if live.market_open(now):
        return None
    with SessionLocal() as db:
        if not (settings_store.get(db, "opt_auto") and settings_store.get(db, "opt_auto_closed")):
            return None
        out = await optionpaper.auto_place(db, client, live.watch_rows(db), now, live.state["prices"], force=False, note=closed_note(now))
    if out["placed"]:
        await live.hub.broadcast({"type": "option-paper", "event": "order placed"})
        for o in out["placed"]:
            telegram.notify(f"Option paper order placed (market closed): {o['label']}")
    return out


def closed_timeframes(now: datetime) -> list[str]:
    """Fetched timeframes with a bar that closed in the last five minutes. 30-minute bars close at
    :15 and :45, and the last one at 15:30. The 1h and 4h bars are rebuilt from the 30-minute ones."""
    tfs = ["5m"]
    if now.minute % 30 in range(15, 20) or now.time() >= time(15, 30):
        tfs.append("30m")
    return tfs


async def bar_close(client, now: datetime | None = None):
    now = now or data_sync.now_ist()
    if not (time(9, 20) <= now.time() <= time(15, 36)):
        return None
    return await sync_and_scan(client, "bar close", closed_timeframes(now), retry_if_late=True, now=now, force=False, smart=True)


async def location_recheck(client=None, now: datetime | None = None):
    """Every 5 minutes in market hours: replan the stocks whose location changed at the live price (see
    engine.location). Nothing to do when the location is read at the close, or there is no fresh live price."""
    from ..engine import location, locprice
    now = now or data_sync.now_ist()
    poll = live.state.get("last_poll")
    if not live.market_open(now) or poll is None or now - poll > locprice.LIVE_MAX_AGE:
        return None
    with SessionLocal() as db:
        if not locprice.on(db):
            return None
        ready = set(status.ready_keys(db, _universe(db)))
    prices = {k: v for k, v in live.state["prices"].items() if k in ready}

    def work():
        with SessionLocal() as db:
            return location.find(db, prices, now)
    todo = await asyncio.to_thread(work)
    for key, tfs, why in todo:
        try:
            await scanpool.scan(key, True, now, tfs)
        except Exception as exc:                  # one stock failing never stops the others
            log.warning("location recheck %s: %s", key, exc)
    live.state["location"] = {"time": now.isoformat(timespec="seconds"), "checked": len(prices), "replanned": len(todo),
                              "why": [f"{k.split('|')[-1]}: {w[0]}" for k, _, w in todo[:20]]}
    return todo


async def queued_downloads(client, now: datetime | None = None):
    """Stocks in the list that were never downloaded (a big list added in market hours, or interrupted): download
    and scan them now. Runs after the close and on Saturday; does nothing when there are none."""
    with SessionLocal() as db:
        keys = _universe(db)
        waiting = fno_first(db, [k for k, v in status.overview(db, keys).items() if not v["ready"] and v["state"] not in ("downloading", "scanning")])
    if not waiting:
        return None
    return await run_job("new instruments", lambda d, report: download_new(client, waiting, report))


async def index_update(client, now: datetime | None = None):
    """Keep chosen lists up to date (setting index_watch, e.g. ["nifty500", "fno"]): new members are added and
    downloaded; members that left are only marked (setting index_left), never removed, since they may hold a trade."""
    from ..data import indices
    with SessionLocal() as db:
        watch = [n for n in (settings_store.get(db, "index_watch") or []) if n in indices.LABELS]
    if not watch:
        return None
    added: list[str] = []

    async def work(db, report):
        uni = _universe(db)
        left = dict(settings_store.get(db, "index_left") or {})
        notes = []
        for name in watch:
            try:
                rows = indices.match(db, (await indices.members(db, name))[0], set(uni))
            except indices.IndexListError as exc:
                notes.append(f"{indices.LABELS[name]}: {exc}")
                continue
            now_keys = [r["instrument_key"] for r in rows if r["found"]]
            before = settings_store.get(db, f"index_members:{name}") or []
            for k in before:
                if k not in now_keys and k in uni:
                    left[k] = indices.LABELS[name]
            for k in now_keys:
                left.pop(k, None)
                if k not in uni:
                    uni.append(k)
                    added.append(k)
            settings_store.put(db, f"index_members:{name}", now_keys)
            notes.append(f"{indices.LABELS[name]}: {len(now_keys)} members")
        settings_store.put(db, "index_left", {k: v for k, v in left.items() if k in uni})
        if added:
            settings_store.put(db, "universe", uni)
            for k in added:
                status.mark(db, k, "queued")
        report("; ".join(notes) + f"; {len(added)} new added")
    job = await run_job("index update", work)
    if added:
        await queued_downloads(client, now)
    return job


async def option_snapshots(client, now: datetime | None = None):
    """Save the nearest-expiry option chain for the indices in the stock list and for instruments with a
    watched setup. This is what open interest history and IV percentile are built from."""
    now = now or data_sync.now_ist()
    if not live.market_open(now):
        return None

    async def work(db, report):
        keys = [k for k in _universe(db) if "_INDEX|" in k] + sorted({z.instrument_key for z, _ in live.watch_rows(db)})
        saved = 0
        for key in dict.fromkeys(keys):
            exp = options.expiries(db, key, now.date())
            if not exp:
                continue
            saved += options.save_snapshot(db, key, exp[0], await client.option_chain(key, exp[0]), now)
        report(f"{saved} option rows saved")
    return await run_job("options", work)


async def health(client):
    """Repair recent gaps, and clear out old log rows."""
    async def work(db, report):
        gappy = sorted({s.instrument_key for s in db.query(SyncState).filter(SyncState.gaps > 0)})
        for key in gappy:
            await data_sync.sync_symbol(db, client, key, repair_days=30)
        now = data_sync.now_ist()
        db.execute(delete(Rejection).where(Rejection.ts < now - timedelta(days=90)))
        options.prune(db, now)
        from ..sim import optioncandles
        optioncandles.prune(db, now)
        db.commit()
        gone = await asyncio.to_thread(prune_old_zones)
        report(f"{len(gappy)} instruments repaired, {gone} old used-up zones removed, old log rows cleared")
    return await run_job("health", work)


def prune_old_zones() -> int:
    """Remove zones that were used up long ago. Own session: runs in a worker thread. A clean-up only: if the database
    is busy (a table being emptied or locked), it is skipped and simply runs again next time."""
    from sqlalchemy.exc import OperationalError
    with SessionLocal() as db:
        try:
            return scanner.prune_closed(db)
        except OperationalError as exc:
            db.rollback()
            log.warning("old zone clean-up skipped, the database was busy: %s", exc.orig)
            return 0


def build(client) -> AsyncIOScheduler:
    sch = AsyncIOScheduler(timezone="Asia/Kolkata", job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 120})
    days = "mon-fri"
    sch.add_job(morning_prep, CronTrigger(day_of_week=days, hour=8, minute=45), args=[client], id="morning prep")
    sch.add_job(sync_and_scan, CronTrigger(day_of_week=days, hour=9, minute=0), args=[client, "catch-up"], id="catch-up")
    # one minute and fifteen seconds after each 5-minute bar ends, 09:21 to 15:31
    sch.add_job(bar_close, CronTrigger(day_of_week=days, hour="9-15", minute="1-59/5", second=15), args=[client], id="bar close")
    sch.add_job(sync_and_scan, CronTrigger(day_of_week=days, hour=15, minute=40), args=[client, "end of day"],
                kwargs={"daily_from_5m": True}, id="end of day")
    # Upstox's official daily candles (closing auction price) replace the ones built at 15:40, then everything is rescanned.
    sch.add_job(sync_and_scan, CronTrigger(day_of_week=days, hour=18, minute=30), args=[client, "evening daily candles"],
                kwargs={"timeframes": ["1d"]}, id="evening daily")
    sch.add_job(location_recheck, CronTrigger(day_of_week=days, hour="9-15", minute="4-59/5", second=30), args=[client], id="location recheck")
    sch.add_job(option_snapshots, CronTrigger(day_of_week=days, hour="9-15", minute="3-59/5"), args=[client], id="options")
    sch.add_job(health, CronTrigger(day_of_week=days, hour=16, minute=0), args=[client], id="health")
    sch.add_job(queued_downloads, CronTrigger(day_of_week=days, hour=15, minute=50), args=[client], id="queued downloads")
    sch.add_job(index_update, CronTrigger(day_of_week="sat", hour=10, minute=0), args=[client], id="index update")
    sch.add_job(queued_downloads, CronTrigger(day_of_week="sat", hour=10, minute=30), args=[client], id="weekend downloads")
    return sch
