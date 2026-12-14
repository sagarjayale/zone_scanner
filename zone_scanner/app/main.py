"""FastAPI app. Phases 1 to 3: login, data sync, zone engine and scan APIs.
Open /docs to call every endpoint by hand."""
import asyncio
from types import SimpleNamespace
from contextlib import asynccontextmanager
import csv
import io
from datetime import date, datetime, timedelta

from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

import logging
import os
import time

from . import config, live, settings_store, status
from .alerts import telegram
from .data import indices
from .data import forming
from .data import sync as data_sync
from .db import SessionLocal, engine, ensure_database, ensure_schema, get_db
from .engine import plan as plans
from .engine import confirm
from .engine import eye
from .engine import result as results
from .jobs import scheduler as jobs
from .jobs import scanpool
from .jobs import runner as job_runner
from .jobs.runner import run_job, start_job
from .engine import scanner
from .engine.link import ACTIVE
from .models import (BacktestRun, BacktestTrade, Candle, Instrument, Job, ModeResult, PaperOrder, PaperTrade, Rejection, Setting,
                     SyncState, TradePlan, Zone, ZoneEvent)
from .options import chain as options
from .sim import backtest as bt
from .sim import scancheck
from .sim import paper
from .sim import trailing
from .sim import optionbacktest, optionpaper
from .models import OptionBacktestRun, OptionBacktestTrade, OptionPaperTrade
from .engine import costs
from .sim.replay import SESSIONS, ReplaySession
from .upstox.client import TokenMissing, UpstoxClient, UpstoxError


log = logging.getLogger("zone_scanner")


def current_token() -> str:
    with SessionLocal() as db:
        tok = settings_store.get(db, "access_token")
    return tok or config.ENV_TOKEN


client = UpstoxClient(current_token)
# GTF-2: trade score and entry types 1, 2 and 3 from the course; a close inside a zone no longer ends it.
# GTF-3: zone marking as in the course: exciting leg-in, leg-out closing beyond the whole leg-in, exceptional distal line, gap candles.
# GTF-4: zones found, tested, used up and scored as scanner.py v6.4 does, with its history windows (the course marking stays a setting).
# GTF-5: the nearest HTF demand and supply must never have been tested (GTF PDF page 31); results and plans are rebuilt.
RULES_VERSION = "GTF-5"
ZONE_BUILD = "body-order-1"     # zones are found again once (paper kept) when this changes


RESET_TABLES = (ModeResult, ZoneEvent, TradePlan, Zone, Rejection)   # what a change of rules clears; candles are kept


def clear_zone_tables(report=lambda text: None, tries: int = 40, pause: float = 15.0) -> None:
    """Empty the tables a change of rules makes stale. On MySQL with TRUNCATE, which takes a moment whatever the size,
    waiting at most 30 seconds for a lock each time; if another connection holds the table, it waits and tries again
    (up to ten minutes) and says so on the job. On SQLite with DELETE."""
    import time as _time
    from sqlalchemy import text as sql
    from sqlalchemy.exc import OperationalError
    for model in RESET_TABLES:
        name = model.__tablename__
        for attempt in range(1, tries + 1):
            try:
                with engine.begin() as conn:
                    if engine.dialect.name == "mysql":
                        conn.execute(sql("SET SESSION lock_wait_timeout = 30, innodb_lock_wait_timeout = 30"))
                        try:
                            conn.execute(sql(f"TRUNCATE TABLE `{name}`"))
                        finally:
                            conn.execute(sql("SET SESSION lock_wait_timeout = DEFAULT, innodb_lock_wait_timeout = DEFAULT"))
                    else:
                        conn.execute(delete(model))
                break
            except OperationalError:
                if attempt == tries:
                    raise
                report(f"waiting for the {name} table: another database connection is holding it (try {attempt} of {tries}). "
                       "Stop any other copy of the app.")
                _time.sleep(pause)
        report(f"cleared {name}")


def reset_zones(db: Session, earlier: str | None = None) -> None:
    """Zones found by an earlier rule set do not carry what the current rules need, so they are cleared once.
    Candles are kept, and every zone is found again from them. Pending paper orders lose their zone and are cancelled.
    The tables are emptied by the background job (clear_zone_tables), never during start-up; here only the small things."""
    for order in db.scalars(select(PaperOrder).where(PaperOrder.status == "pending")).all():
        order.status, order.note = "cancelled", "zone rules changed"
    stale = ["strong_body_pct", "conservative_rr"]          # settings the current rules no longer have
    if earlier in (None, "GTF-1", "GTF-2", "GTF-3"):        # GTF-4 made scanner.py the default marking: earlier choices go back to it
        stale.append("marking_rule")
    if not (earlier or "").startswith("GTF"):              # thresholds saved before the GTF rules would be misread by them
        stale += ["leg_atr_mult", "max_width_atr", "stop_buffer_atr", "min_rr", "max_rr", "atr_period", "approach_atr",
                  "swing_bars", "move_open_targets", "min_score", "leg_body_pct", "base_body_pct"]
    for key in stale:
        row = db.get(Setting, key)
        if row is not None:
            db.delete(row)
    db.commit()


def _fill_counts() -> None:
    """Candle counts kept with each sync row, for rows saved before this version: counted once, in the background."""
    try:
        with SessionLocal() as db:
            n = data_sync.fill_missing_counts(db)
        if n:
            log.info("candle counts filled in for %d timeframes", n)
    except Exception:
        log.exception("could not fill in the candle counts; the Data page shows 0 until the next sync")


async def rescan_all() -> None:
    """After the rules changed: empty the zone tables, then find every zone again from the stored candles, in the
    background. No download is needed. The setting rules_reset_pending stays on until this has finished, so an app that
    was stopped half way does it again at the next start."""
    async def work(d, report):
        report("clearing the zones of the earlier rules")
        await asyncio.to_thread(clear_zone_tables, report)
        with SessionLocal() as db:
            for st in db.scalars(select(SyncState)).all():
                st.last_scanned_ts = None
            for model in (ZoneEvent, TradePlan, Zone):            # anything a scheduled scan wrote meanwhile
                db.execute(delete(model))
            db.commit()
            keys = universe(db)
        if keys:
            await jobs.each_instrument(keys, lambda key: jobs.prepare(client, key, download=False), report)
        with SessionLocal() as db:
            row = db.get(Setting, "rules_reset_pending")
            if row is not None:
                db.delete(row)
                db.commit()
    await run_job("rebuild after a rule change", work)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_database()
    ensure_schema()
    with SessionLocal() as db:
        earlier = settings_store.get(db, "engine_rules")
        if earlier != RULES_VERSION:            # only small changes here; the tables are emptied in the background
            reset_zones(db, earlier)
            settings_store.put(db, "rules_reset_pending", True)
            settings_store.put(db, "engine_rules", RULES_VERSION)
        rebuilt = bool(settings_store.get(db, "rules_reset_pending"))
        left = job_runner.mark_left_over(db)
        if left:
            log.info("%d jobs left running by the last stop were closed as 'stopped by restart'", left)
        # Zones built before the body size order came in are found again once, stock by stock (paper is kept).
        body_rebuild = not rebuilt and settings_store.get(db, "zones_built_with") != ZONE_BUILD
        if rebuilt:
            settings_store.put(db, "zones_built_with", ZONE_BUILD)
        status.adopt_existing(db, list(settings_store.get(db, "universe") or []))
    sched = None
    if os.getenv("SCHEDULER_ENABLED", "1") == "1":   # set to 0 to run the pages and APIs without the schedule
        sched = jobs.build(client)
        sched.start()
        live.start_poller(client)
    app.state.scheduler = sched
    if rebuilt:     # the zones were cleared for the new rules: find them again right away, nothing waits for it
        asyncio.get_running_loop().create_task(rescan_all())
    elif body_rebuild and os.getenv("SCHEDULER_ENABLED", "1") == "1":
        asyncio.get_running_loop().create_task(rebuild_after_upgrade())
    if sched and not rebuilt:   # zones used up long ago are cleared in the background (not while the rebuild empties the tables)
        asyncio.get_running_loop().create_task(asyncio.to_thread(jobs.prune_old_zones))
    asyncio.get_running_loop().create_task(asyncio.to_thread(_fill_counts))   # once: candle counts for the Data page
    yield
    if sched:
        sched.shutdown(wait=False)
    scanpool.shutdown()
    task = live.state.get("task")
    if task:
        task.cancel()
    await client.close()


app = FastAPI(title="Zone scanner", version="0.4", lifespan=lifespan)

SLOW_SECONDS = 1.0


@app.middleware("http")
async def slow_requests(request, call_next):
    """Every API call slower than SLOW_SECONDS is written to the log with its time, so a slow page can be traced."""
    began = time.perf_counter()
    response = await call_next(request)
    took = time.perf_counter() - began
    if took > SLOW_SECONDS and request.url.path.startswith("/api/"):
        log.warning("slow request: %s %s took %.2f s", request.method, request.url.path + (f"?{request.url.query}" if request.url.query else ""), took)
    return response
WEB = Path(__file__).parent / "web"
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/scanner")


@app.exception_handler(TokenMissing)
async def _no_token(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=401)


@app.exception_handler(UpstoxError)
async def _upstox_failed(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=502)


@app.get("/paper", include_in_schema=False)
def paper_page():
    return FileResponse(WEB / "paper.html")


@app.get("/option-paper", include_in_schema=False)
def option_paper_page():
    return FileResponse(WEB / "optionpaper.html")


@app.get("/option-backtest", include_in_schema=False)
def option_backtest_page():
    return FileResponse(WEB / "optionbacktest.html")


@app.get("/options", include_in_schema=False)
def options_page():
    return FileResponse(WEB / "options.html")


@app.get("/settings", include_in_schema=False)
def settings_page():
    return FileResponse(WEB / "settings.html")


@app.get("/scanner", include_in_schema=False)
def scanner_page():
    return FileResponse(WEB / "scanner.html")


@app.get("/chart", include_in_schema=False)
def chart_page():
    return FileResponse(WEB / "chart.html")


@app.get("/backtest", include_in_schema=False)
def backtest_page():
    return FileResponse(WEB / "backtest.html")


@app.get("/data", include_in_schema=False)
def data_page():
    return FileResponse(WEB / "data.html")


@app.get("/eye", include_in_schema=False)
def eye_page():
    return FileResponse(WEB / "eye.html")


@app.get("/premium", include_in_schema=False)
def premium_page():
    return FileResponse(WEB / "premium.html")


_EYE_BUILDING: set[str] = set()


async def _store_eye_missing(keys: list[str]) -> None:
    """EYE rows of stocks scanned before these rows existed: saved in the scan workers, in the background."""
    for key in keys:
        try:
            await scanpool.call(key, scanner.store_eye, key)
        except Exception:
            log.exception("could not save the GTF EYE rows of %s", key)
        finally:
            _EYE_BUILDING.discard(key)


def _eye_board(mode: str, freshness: str = "fresh") -> tuple[dict, list[str]]:
    with SessionLocal() as db:
        keys = status.ready_keys(db, universe(db))
        approach = float(settings_store.get(db, "approach_pct") or 1.0)
        th = settings_store.thresholds(db, config.MODES[mode][0])
        rows, missing = eye.scan(db, keys, mode, live.state["prices"], approach, th, freshness)
        return {"mode": mode, "freshness": freshness, "frames": list(config.MODES[mode]), "approach_pct": approach, "react_candles": eye.REACT_CANDLES,
                "react_max_r": eye.REACT_MAX_R, "max_tests": int(th["max_wick_tests"]), "rows": rows,
                "waiting": len(missing)}, missing


@app.get("/api/eye", tags=["scan"])
async def eye_list(mode: str = "DAILY", freshness: str = "fresh"):
    """GTF EYE and Premium pages: for every stock of the list, where the price stands against its HTF demand and
    supply zones of the mode (in the zone, reacting from it, approaching it), its daily ATR %, its at-the-money IV and
    IV percentile when it has options, and the saved GTF signal. Read from the rows each scan saves, in one query; only
    the live price is applied here. Stocks with no saved row yet are counted in "waiting" and saved in the background.
    freshness: which zones count, by the tests they had before the touch going on or just made: fresh (none: the
    zones the GTF location uses, until this touch), tested (at most 1) or all (any active zone)."""
    mode = mode.upper()
    if mode not in eye.EYE_MODES:
        raise HTTPException(400, f"mode must be one of {list(eye.EYE_MODES)}")
    if freshness not in eye.FRESHNESS:
        raise HTTPException(400, f"freshness must be one of {list(eye.FRESHNESS)}")
    board, missing = await asyncio.to_thread(_eye_board, mode, freshness)
    new = [k for k in missing if k not in _EYE_BUILDING]
    if new:
        _EYE_BUILDING.update(new)
        asyncio.get_running_loop().create_task(_store_eye_missing(new))
    return board


def row(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


def resolve(db: Session, symbol: str) -> str:
    """Accepts an instrument key (NSE_EQ|INE...) or a trading symbol (RELIANCE, NIFTY)."""
    if "|" in symbol:
        return symbol
    inst = db.scalars(select(Instrument).where(Instrument.symbol == symbol.upper(),
                                               Instrument.segment.in_(("NSE_EQ", "NSE_INDEX")))).first()
    if not inst:
        raise HTTPException(404, f"Unknown symbol {symbol}. Refresh instruments or pass the instrument key.")
    return inst.instrument_key


def universe(db: Session) -> list[str]:
    return list(settings_store.get(db, "universe") or [])


# ---------------------------------------------------------------- auth (3)
@app.get("/auth/login", tags=["auth"])
def auth_login():
    if not config.API_KEY:
        raise HTTPException(400, "UPSTOX_API_KEY is not set in .env")
    return RedirectResponse(client.login_url())


@app.get("/auth/callback", tags=["auth"])
async def auth_callback(code: str, db: Session = Depends(get_db)):
    try:
        token = await client.exchange_code(code)
    except UpstoxError as exc:
        raise HTTPException(400, str(exc))
    settings_store.put(db, "access_token", token)
    settings_store.put(db, "token_time", data_sync.now_ist().isoformat())
    return {"status": "logged in"}


@app.get("/api/auth/status", tags=["auth"])
async def auth_status(check: bool = False, db: Session = Depends(get_db)):
    """check=true makes one Upstox call to confirm the token still works."""
    has = bool(current_token())
    out = {"has_token": has, "token_time": settings_store.get(db, "token_time"), "valid": None}
    if has and check:
        try:
            await client.profile()
            out["valid"] = True
        except UpstoxError:
            out["valid"] = False
    return out


# ---------------------------------------------------------------- data (7)
def _keys(db: Session, symbols) -> list[str]:
    if symbols in (None, "all"):
        return universe(db)
    return [resolve(db, s) for s in symbols]


@app.post("/api/data/sync", tags=["data"])
async def data_sync_many(symbols: list[str] | str = Body("all"), timeframes: list[str] | None = Body(None),
                         repair: bool = Body(False), db: Session = Depends(get_db)):
    """Download what is missing and scan it, one instrument after another in the background. Each instrument
    becomes available on the pages as soon as it is done; the rest carry on. repair=true also re-fetches the
    last 30 days of intraday candles to fill gaps."""
    keys = _keys(db, symbols)

    async def work(d, report):
        await jobs.each_instrument(keys, lambda key: jobs.prepare(client, key, timeframes, repair), report)
    return {"job_id": start_job("sync and scan", work), "symbols": len(keys)}


@app.post("/api/data/backfill", tags=["data"])
async def data_backfill(symbols: list[str] | str = Body("all", embed=True), db: Session = Depends(get_db)):
    """Full history download, ignoring the sync marker, followed by a scan."""
    keys = _keys(db, symbols)

    async def work(d, report):
        await jobs.each_instrument(keys, lambda key: jobs.prepare(client, key, full=True), report)
    return {"job_id": start_job("full download", work), "symbols": len(keys)}


@app.post("/api/data/sync/{symbol:path}", tags=["data"])
async def data_sync_one(symbol: str, db: Session = Depends(get_db)):
    key = resolve(db, symbol)
    try:
        return {"instrument_key": key, "written": await data_sync.sync_symbol(db, client, key)}
    except TokenMissing as exc:
        raise HTTPException(401, str(exc))
    except UpstoxError as exc:
        raise HTTPException(502, str(exc))


@app.get("/api/data/status", tags=["data"])
def data_status(db: Session = Depends(get_db)):
    """Per instrument and timeframe: candles stored (kept at each sync, never counted here), last candle, gaps."""
    states = db.scalars(select(SyncState).order_by(SyncState.instrument_key)).all()
    return {"api_calls": client.throttle.used(), "status": status.overview(db, universe(db)), "scan_workers": scanpool.workers(),
            "rows": [{**row(s), "candles": s.candles or 0} for s in states]}


@app.get("/api/candles/{symbol:path}", tags=["data"])
def candles(symbol: str, tf: str = "1d", start: datetime | None = None, end: datetime | None = None,
            limit: int = Query(500, le=8000), first: bool = False, db: Session = Depends(get_db)):
    """The newest `limit` candles in the range, or with first=true the earliest ones (used to play forward from a date)."""
    if tf not in config.TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {config.TIMEFRAMES}")
    if first:
        df = data_sync.load_candles(db, resolve(db, symbol), tf, since=start, until=end).head(limit)
    else:
        df = data_sync.load_candles(db, resolve(db, symbol), tf, since=start, until=end, last=limit)
    df["ts"] = df["ts"].astype(str) if not df.empty else df["ts"]
    return df.to_dict("records")


@app.get("/api/chart/{symbol:path}", tags=["data"])
def chart_data(symbol: str, tf: str = "1d", mode: str = "MONTHLY", limit: int = Query(1500, le=8000), old: bool = False,
               overlays: str = "", result: bool = True, db: Session = Depends(get_db)):
    """Everything the chart draws, in one request: the newest candles, the active zones of the timeframe (and the newest
    300 used-up ones with old=true), the active zones of the other timeframes named in overlays (comma separated), and
    the mode's saved result."""
    if tf not in config.TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {config.TIMEFRAMES}")
    key = resolve(db, symbol)
    df = data_sync.load_candles(db, key, tf, last=limit)
    df["ts"] = df["ts"].astype(str) if not df.empty else df["ts"]
    q = select(Zone).where(Zone.instrument_key == key, Zone.timeframe == tf)
    active = [row(z) for z in db.scalars(q.where(Zone.status.in_(ACTIVE)).order_by(Zone.created_ts.desc())).all()]
    used = [row(z) for z in db.scalars(q.where(Zone.status.notin_(ACTIVE)).order_by(Zone.created_ts.desc()).limit(300)).all()] if old else []
    extra = {}
    for otf in [t for t in overlays.split(",") if t and t != tf and t in config.TIMEFRAMES]:
        extra[otf] = [row(z) for z in db.scalars(select(Zone).where(Zone.instrument_key == key, Zone.timeframe == otf, Zone.status.in_(ACTIVE))
                                                 .order_by(Zone.created_ts.desc())).all()]
    res = None
    if result and mode.upper() in config.MODES:
        names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key == key)).all())
        res = _result_row(db, key, mode.upper(), names)
    pending = data_sync.provisional_day(db, key)
    return {"instrument_key": key, "candles": df.to_dict("records"), "zones": active, "old": used, "overlays": extra, "result": res,
            "daily_pending": pending.isoformat() if pending else None}   # that day's daily candle: official close pending


@app.get("/api/forming/{symbol:path}", tags=["data"])
def forming_candle(symbol: str, tf: str = "1d", db: Session = Depends(get_db)):
    """The running candle of this timeframe, for drawing only: never stored, never used to find or test a zone.
    Market open: the stored 5 minute candles of the period and the live price. Market closed: the period of the last
    trading day when it is not finished (on a weekend the month, quarter, half year, year), close = last close."""
    if tf not in config.TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {config.TIMEFRAMES}")
    key = resolve(db, symbol)
    now = data_sync.now_ist()
    is_open = live.market_open(now)
    c = forming.candle(db, key, tf, live.state["prices"].get(key) if is_open else None, now,
                       bool(settings_store.get(db, "fiscal_year")), market_open=is_open)
    return {"candle": c, "market_open": is_open}


@app.post("/api/instruments/refresh", tags=["data"])
async def instruments_refresh():
    async def work(d, report):
        report(f"{await jobs.store_instruments(d, client)} instruments stored")
    return {"job_id": start_job("instruments", work)}


@app.get("/api/jobs/{job_id}", tags=["data"])
def job_status(job_id: int, db: Session = Depends(get_db)):
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "No such job")
    return row(job)


# ---------------------------------------------------------------- scan (6)
@app.post("/api/scan/run", tags=["scan"])
async def scan_run(db: Session = Depends(get_db)):
    """Scan candles not yet scanned, for every instrument in the stock list."""
    keys = universe(db)

    async def work(d, report):
        await jobs.each_instrument(keys, lambda key: jobs.prepare(client, key, download=False), report)
        auto = await jobs.auto_after_scan()          # market closed: automatic orders from this scan, if switched on
        if auto and auto["placed"]:
            report(f"{len(keys)} instruments scanned, {len(auto['placed'])} paper orders placed (market closed)")
        opt = await jobs.option_auto_after_scan(client)
        if opt and opt["placed"]:
            report(f"{len(keys)} instruments scanned, {len(opt['placed'])} option paper orders placed (market closed)")
    return {"job_id": start_job("scan", work), "symbols": len(keys)}


@app.post("/api/scan/{symbol:path}", tags=["scan"])
async def scan_one(symbol: str, sync: bool = True, db: Session = Depends(get_db)):
    """Sync this instrument if a bar has closed since the last stored candle, then scan it."""
    key = resolve(db, symbol)
    synced = None
    if sync and data_sync.needs_sync(db, key):
        try:
            synced = await data_sync.sync_symbol(db, client, key)
        except TokenMissing as exc:
            raise HTTPException(401, str(exc))
        except UpstoxError as exc:
            raise HTTPException(502, str(exc))
    stats = await scanpool.scan(key, True)
    status.mark(db, key, "ready")
    return {"instrument_key": key, "synced": synced, "scan": stats}


def _setup_row(z: Zone, p: TradePlan, names: dict, triggered_ts=None) -> dict:
    ctx = p.context or {}
    return {"zone_id": z.id, "plan_id": p.id, "instrument_key": z.instrument_key,
            "symbol": names.get(z.instrument_key) or z.instrument_key.split("|")[-1], "is_index": "_INDEX|" in z.instrument_key,
            "mode": p.mode, "timeframe": z.timeframe, "side": z.side, "signal": "BUY" if z.side == "demand" else "SELL",
            "pattern": z.pattern, "proximal": z.proximal, "distal": z.distal, "score": z.score, "label": z.label,
            "status": z.status, "wick_tests": z.touches, "touches": z.touches, "base_count": z.base_count, "has_gap": bool(z.has_gap),
            "created_ts": z.created_ts, "plan_status": p.status, "plan_version": p.version, "zone_state": p.zone_state,
            "entry": p.entry, "stop": p.stop, "target": p.target, "reward_risk": p.reward_risk, "plans": p.plans,
            "curve": ctx.get("curve"), "htf_trend": ctx.get("htf_trend"), "itf_trend": ctx.get("itf_trend"),
            "market_state": ctx.get("market_state"), "htf": ctx.get("htf"), "itf": ctx.get("itf"),
            "htf_demand": ctx.get("demand"), "htf_supply": ctx.get("supply"), "allowed": p.allowed,
            "contact_ltf": (p.shared or {}).get("ltf", []) if isinstance(p.shared, dict) else [],
            "contact_htf": (p.shared or {}).get("htf", []) if isinstance(p.shared, dict) else [],
            "triggered_ts": triggered_ts, "price": live.state["prices"].get(z.instrument_key)}


@app.get("/api/setups", tags=["scan"])
def setups(mode: str | None = None, timeframe: str | None = None, side: str | None = None, min_score: float | None = None,
           symbol: str | None = None, include_triggered: bool = False, contact: str | None = None,
           db: Session = Depends(get_db)):
    """Untouched execution zones with a pending plan: the HTF curve and ITF trend of some mode allow the trade.
    A zone can appear once per mode. include_triggered adds setups whose entry was reached today.
    min_score 7 keeps Type 1 zones only; 5 keeps Type 2 and 3 as well. timeframe is the execution zone's timeframe.
    contact keeps setups whose LTF or HTF zone is in contact with a higher timeframe ("any", or one timeframe)."""
    floor = min_score if min_score is not None else settings_store.get(db, "min_score")

    def narrowed(q):
        if mode:
            q = q.where(TradePlan.mode == mode.upper())
        if timeframe:
            q = q.where(Zone.timeframe == timeframe)
        if side:
            q = q.where(Zone.side == side)
        if symbol:
            q = q.where(Zone.instrument_key == resolve(db, symbol))
        return q.where(TradePlan.is_current.is_(True), TradePlan.mode.isnot(None))

    base = select(Zone, TradePlan).join(TradePlan, TradePlan.zone_id == Zone.id)
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.segment.in_(("NSE_EQ", "NSE_INDEX")))).all())
    rows = db.execute(narrowed(base.where(Zone.status == "fresh", TradePlan.status == "pending", Zone.score >= floor))
                      .order_by(Zone.score.desc(), Zone.created_ts.desc())).all()
    out = [_setup_row(z, p, names) for z, p in rows]
    if include_triggered:
        today = datetime.combine(data_sync.now_ist().date(), datetime.min.time())
        hits = dict(db.execute(select(ZoneEvent.zone_id, func.min(ZoneEvent.ts)).where(
            ZoneEvent.event_type.in_(("alert_triggered", "touched")), ZoneEvent.ts >= today).group_by(ZoneEvent.zone_id)).all())
        if hits:
            q = narrowed(base.where(Zone.id.in_(list(hits)), TradePlan.status == "triggered"))
            out += [_setup_row(z, p, names, hits[z.id]) for z, p in db.execute(q).all()]
    if contact:      # "any": some higher timeframe is in contact; or a timeframe such as "1d": that one is
        if contact != "any" and contact not in config.TIMEFRAMES:
            raise HTTPException(400, "contact must be 'any' or a timeframe.")
        tfs = lambda r: {c["tf"] for c in r["contact_ltf"] + r["contact_htf"]}
        out = [r for r in out if (tfs(r) if contact == "any" else contact in tfs(r))]
    return out


@app.get("/api/zones/{symbol:path}", tags=["scan"])
def zones(symbol: str, timeframe: str | None = None, active_only: bool = False, inactive_only: bool = False,
          limit: int = Query(2000, le=5000), db: Session = Depends(get_db)):
    """Zones of one instrument, newest first. active_only: fresh and tested zones. inactive_only: violated and used-up zones."""
    q = select(Zone).where(Zone.instrument_key == resolve(db, symbol))
    if timeframe:
        q = q.where(Zone.timeframe == timeframe)
    if active_only:
        q = q.where(Zone.status.in_(ACTIVE))
    if inactive_only:
        q = q.where(Zone.status.notin_(ACTIVE))
    return [row(z) for z in db.scalars(q.order_by(Zone.created_ts.desc()).limit(limit)).all()]


@app.get("/api/zone/{zone_id}", tags=["scan"])
def zone_detail(zone_id: int, db: Session = Depends(get_db)):
    z = db.get(Zone, zone_id)
    if not z:
        raise HTTPException(404, "No such zone")
    events = db.scalars(select(ZoneEvent).where(ZoneEvent.zone_id == zone_id).order_by(ZoneEvent.ts)).all()
    plans = db.scalars(select(TradePlan).where(TradePlan.zone_id == zone_id).order_by(TradePlan.version)).all()
    return {"zone": row(z), "events": [row(e) for e in events], "plans": [row(p) for p in plans]}


@app.get("/api/rejections", tags=["scan"])
def rejections(symbol: str | None = None, timeframe: str | None = None, limit: int = Query(200, le=2000),
               db: Session = Depends(get_db)):
    q = select(Rejection)
    if symbol:
        q = q.where(Rejection.instrument_key == resolve(db, symbol))
    if timeframe:
        q = q.where(Rejection.timeframe == timeframe)
    return [row(r) for r in db.scalars(q.order_by(Rejection.ts.desc()).limit(limit)).all()]


# ---------------------------------------------------------------- settings (2)
HIDDEN_KEYS = {"access_token", "token_time", "telegram_token"}   # never returned by the API
READ_ONLY_KEYS = {"index_left", "symbols", "telegram_configured", "sync_job_id", "ready", "status", "engine_rules", "rules_reset_pending"}   # computed values, ignored if sent back


@app.get("/api/settings", tags=["system"])
def settings_get(db: Session = Depends(get_db)):
    out = dict(config.DEFAULTS)
    for s in db.scalars(select(Setting)).all():
        if s.key not in HIDDEN_KEYS and not s.key.startswith("index_members:"):     # saved list snapshots stay server-side
            out[s.key] = s.value
    keys = out.get("universe") or []
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all())
    out["symbols"] = {k: names.get(k) or k.split("|")[-1] for k in keys}
    out["ready"] = status.ready_keys(db, keys)            # the pages offer only these
    out["status"] = status.overview(db, keys)
    out["telegram_configured"] = telegram.configured()
    return out


def _check_trailing(values: dict) -> None:
    """The trailing stop settings from the Settings page."""
    if values.get("trail_method") is not None and values["trail_method"] not in trailing.METHODS:
        raise HTTPException(400, f"trail_method must be one of {list(trailing.METHODS)}.")
    if values.get("trail_tf") is not None and values["trail_tf"] not in trailing.TIMEFRAMES:
        raise HTTPException(400, "trail_tf must be 'live', 'ltf' or 'itf'.")
    if values.get("trail_lock_target") is not None and values["trail_lock_target"] not in trailing.LOCK_TARGET:
        raise HTTPException(400, "trail_lock_target must be 'move' or 'close'.")
    for k in ("trail_keep_target", "trail_lock_behind"):
        if values.get(k) is not None and not isinstance(values[k], bool):
            raise HTTPException(400, f"{k} must be true or false.")
    ranges = {"trail_start_r": (0.25, 10, "Start trailing at must be from 0.25 to 10 R."),
              "trail_atr_mult": (0.5, 10, "ATR multiple must be from 0.5 to 10."),
              "trail_swing": (1, 5, "Swing candles must be from 1 to 5."),
              "trail_lock_pct": (1, 100, "Lock step must be from 1 to 100%."),
              "trail_lock_gap_pct": (0, 100, "Lock gap must be from 0 to 100% of a step.")}
    for k, (lo, hi, msg) in ranges.items():
        if values.get(k) is not None:
            try:
                v = float(values[k])
            except (TypeError, ValueError):
                raise HTTPException(400, msg)
            if not lo <= v <= hi or (k == "trail_swing" and v != int(v)):
                raise HTTPException(400, msg)


def _check_option_paper(values: dict) -> None:
    """The option paper settings."""
    if values.get("opt_days_rule") is not None and values["opt_days_rule"] not in ("mode", "one"):
        raise HTTPException(400, "opt_days_rule must be 'mode' or 'one'.")
    for k, lo, hi, whole, msg in (("opt_mode_delta", 0.05, 0.95, False, "a delta from 0.05 to 0.95"),
                                  ("opt_mode_min_days", 0, 365, True, "whole days from 0 to 365")):
        table = values.get(k)
        if table is None:
            continue
        if not isinstance(table, dict) or any(m not in config.MODES for m in table):
            raise HTTPException(400, f"{k} must map modes ({', '.join(config.MODES)}) to {msg}.")
        for m, v in table.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi or (whole and v != int(v)):
                raise HTTPException(400, f"{k}: {m} must be {msg}.")
    if values.get("opt_lot_mode") is not None and values["opt_lot_mode"] not in optionpaper.LOT_MODES:
        raise HTTPException(400, "opt_lot_mode must be 'fixed' or 'risk'.")
    if values.get("opt_strike_rule") is not None and values["opt_strike_rule"] not in optionpaper.RULES:
        raise HTTPException(400, f"opt_strike_rule must be one of {list(optionpaper.RULES)}.")
    for k in ("opt_auto", "opt_auto_closed"):
        if values.get(k) is not None and not isinstance(values[k], bool):
            raise HTTPException(400, f"{k} must be true or false.")
    if values.get("opt_expiry_close") is not None:
        t = str(values["opt_expiry_close"])
        try:
            h, m = t.split(":")
            ok = 9 <= int(h) <= 15 and 0 <= int(m) <= 59 and len(m) == 2 and (int(h), int(m)) <= (15, 29)
        except ValueError:
            ok = False
        if not ok:
            raise HTTPException(400, "opt_expiry_close must be a time from 09:15 to 15:29, like 15:15.")
    ranges = {"opt_paper_capital": (10000, 1e9, "Option capital must be from 10,000 to 100 crore."),
              "opt_paper_risk_pct": (0.1, 10, "Option risk per trade must be from 0.1 to 10%."),
              "opt_min_days": (0, 60, "Minimum days to expiry must be from 0 to 60."),
              "opt_max_premium_pct": (1, 100, "Max premium per trade must be from 1 to 100%."),
              "opt_auto_min_score": (0, 10, "Automatic score must be from 0 to 10."),
              "opt_auto_min_htf": (0, 10, "Automatic HTF score must be from 0 (any) to 10."),
              "paper_auto_min_htf": (0, 10, "Automatic HTF score must be from 0 (any) to 10."),
              "opt_premium_stop_pct": (0, 95, "Premium stop must be from 0 (off) to 95%."),
              "opt_fixed_lots": (1, 50, "Fixed lots must be a whole number from 1 to 50."),
              "opt_max_risk": (0, 1e8, "Max risk an order must be 0 (no limit) or more.")}
    for k, (lo, hi, msg) in ranges.items():
        if values.get(k) is not None:
            try:
                v = float(values[k])
            except (TypeError, ValueError):
                raise HTTPException(400, msg)
            if not lo <= v <= hi or (k in ("opt_min_days", "opt_fixed_lots") and v != int(v)):
                raise HTTPException(400, msg)


@app.put("/api/settings", tags=["system"])
async def settings_put(values: dict = Body(...), db: Session = Depends(get_db)):
    """Save thresholds, the stock list (key 'universe'), per-timeframe overrides (key 'thresholds:<tf>'),
    paper trading settings, or the Telegram bot token and chat id. Instruments new to the stock list are
    synced and scanned in the background."""
    if "location_price" in values and values["location_price"] not in ("cmp", "close"):
        raise HTTPException(400, "location_price must be 'cmp' or 'close'.")
    if "trend_running_candle" in values and not isinstance(values["trend_running_candle"], bool):
        raise HTTPException(400, "trend_running_candle must be true or false.")
    if "direction_rule" in values and values["direction_rule"] not in ("location", "trend"):
        raise HTTPException(400, "direction_rule must be 'location' or 'trend'.")
    if "body_size_rule" in values and values["body_size_rule"] not in ("strict", "soft", "off"):
        raise HTTPException(400, "body_size_rule must be 'strict', 'soft' or 'off'.")
    if "body_soft_ratio" in values:
        try:
            ratio = float(values["body_soft_ratio"])
        except (TypeError, ValueError):
            ratio = -1
        if not 0 < ratio <= 1.5:
            raise HTTPException(400, "body_soft_ratio must be a number above 0 and at most 1.5 (0.8 = leg-out at least 80% of leg-in).")
        values["body_soft_ratio"] = ratio
    if "marking_rule" in values and values["marking_rule"] not in ("scanner", "pdf"):
        raise HTTPException(400, "marking_rule must be 'scanner' or 'pdf'.")
    if "nse_product" in values and values["nse_product"] not in ("delivery", "intraday"):
        raise HTTPException(400, "nse_product must be 'delivery' or 'intraday'.")
    if "htf_zone_pick" in values and values["htf_zone_pick"] not in ("fresh", "any"):
        raise HTTPException(400, "htf_zone_pick must be 'fresh' or 'any'.")
    if "zone_history" in values and values["zone_history"] not in ("scanner", "all"):
        raise HTTPException(400, "zone_history must be 'scanner' or 'all'.")
    if "entry_23" in values and values["entry_23"] not in ("TYPE_2", "TYPE_3"):
        raise HTTPException(400, "entry_23 must be 'TYPE_2' or 'TYPE_3'.")
    for k in ("ltf_min_bases", "ltf_max_bases"):
        if k in values:
            try:
                n = float(values[k])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a whole number from 0 to 20.")
            if n != int(n) or not 0 <= n <= 20:
                raise HTTPException(400, f"{k} must be a whole number from 0 to 20.")
            values[k] = int(n)
    if int(values.get("ltf_min_bases", 0) or 0) and int(values.get("ltf_max_bases", 0) or 0) \
            and int(values["ltf_min_bases"]) > int(values["ltf_max_bases"]):
        raise HTTPException(400, "The minimum base candles cannot be more than the maximum.")
    if "itf_rule" in values and values["itf_rule"] not in ("pct", "atr"):
        raise HTTPException(400, "itf_rule must be 'pct' or 'atr'.")
    for k, lo, hi in (("min_stop_pct", 0, 20), ("itf_slope_pct", 0.001, 5), ("itf_atr_mult", 0.01, 5)):
        if k in values:
            try:
                v = float(values[k])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number from {lo} to {hi}.")
            if not lo <= v <= hi:
                raise HTTPException(400, f"{k} must be a number from {lo} to {hi}.")
    for k in ("skip_reaction_zones", "check_next_htf", "paper_auto_closed"):
        if k in values and not isinstance(values[k], bool):
            raise HTTPException(400, f"{k} must be true or false.")
    if "smart_sync_above" in values:
        try:
            n = int(values["smart_sync_above"])
        except (TypeError, ValueError):
            raise HTTPException(400, "smart_sync_above must be a whole number from 0 (off) to 2000.")
        if not 0 <= n <= 2000:
            raise HTTPException(400, "smart_sync_above must be a whole number from 0 (off) to 2000.")
        values["smart_sync_above"] = n
    if "index_watch" in values:
        w = values["index_watch"]
        if not isinstance(w, list) or any(n not in indices.LABELS for n in w):
            raise HTTPException(400, f"index_watch must be a list of: {', '.join(indices.LABELS)}.")
        values["index_watch"] = sorted(set(w))
    _check_trailing(values)
    _check_option_paper(values)
    if any(k.startswith("opt_") or k in ("paper_risk_pct",) for k in values):
        optionpaper._previews.clear()             # the option shown for each signal follows the new settings
    before = set(universe(db))
    for k, v in values.items():
        if k in ("access_token", "token_time"):
            raise HTTPException(400, f"{k} cannot be set here. Use Log in with Upstox.")
        if k in READ_ONLY_KEYS:
            continue
        settings_store.put(db, k, v)
    added = [k for k in universe(db) if k not in before]
    job_id, deferred = None, False
    if added:
        added = jobs.fno_first(db, added)
        later = len(added) > jobs.BIG_ADD and live.market_open(data_sync.now_ist())
        for key in added:
            if not status.overview(db, [key])[key]["ready"]:
                status.mark(db, key, "queued", "waits for the market close (15:50)" if later else None)
        if later:
            deferred = True        # a big list downloads after the close, so the day's candle calls stay with live trading
        else:
            job_id = start_job("new instruments", lambda d, report: jobs.download_new(client, added, report))
    return {**settings_get(db), "sync_job_id": job_id, "download_deferred": deferred}


@app.get("/api/instruments/search", tags=["system"])
def instruments_search(q: str = Query(..., min_length=2), db: Session = Depends(get_db)):
    """Find stocks and indices by symbol or name, for the stock list."""
    like = f"%{q.strip()}%"
    rows = db.scalars(select(Instrument).where(Instrument.segment.in_(("NSE_EQ", "NSE_INDEX")),
                                               Instrument.symbol.ilike(like) | Instrument.name.ilike(like))
                      .order_by(func.length(Instrument.symbol)).limit(20)).all()
    return [{"instrument_key": i.instrument_key, "symbol": i.symbol, "name": i.name, "segment": i.segment} for i in rows]


@app.get("/api/instruments/index/{name}", tags=["system"])
async def instruments_index(name: str, db: Session = Depends(get_db)):
    """Current members of an index (Nifty 50, Next 50, Bank, Midcap 100, Nifty 100, 200, 500, Midcap 150, Smallcap 250),
    read from the official NSE Indices file, or "fno": every stock with options in the Upstox instruments file.
    Matched to Upstox instruments, ready to add to the stock list."""
    if not db.scalar(select(func.count()).select_from(Instrument)):
        raise HTTPException(400, "The instruments file has not been downloaded yet. Use Refresh instruments on the Data page first.")
    if name not in indices.LABELS:
        raise HTTPException(400, f"Unknown list. Choose one of: {', '.join(indices.LABELS)}.")
    try:
        wanted, url = await indices.members(db, name)
    except indices.IndexListError as exc:
        raise HTTPException(502, str(exc))
    rows = indices.match(db, wanted, set(universe(db)))
    watch = list(settings_store.get(db, "index_watch") or [])
    return {"index": indices.LABELS[name], "name": name, "source": url, "count": len(rows), "rows": rows, "watched": name in watch}


@app.get("/api/instruments/progress", tags=["system"])
def instruments_progress(db: Session = Depends(get_db)):
    """How far the download of new stocks has got: stocks never ready yet, by state, and a rough time left
    (about 25 Upstox calls per new stock, at the app's cap of 950 candle calls per 30 minutes)."""
    keys = universe(db)
    view = status.overview(db, keys)
    counts: dict[str, int] = {}
    for v in view.values():
        if not v["ready"]:
            counts[v["state"]] = counts.get(v["state"], 0) + 1
    waiting = sum(counts.values())
    minutes = round(waiting * jobs.CALLS_PER_NEW_STOCK / jobs.CANDLE_CALLS_PER_30M * 30) if waiting else 0
    left = settings_store.get(db, "index_left") or {}
    return {"total": len(keys), "ready": len(keys) - waiting, "waiting": waiting, "states": counts, "minutes_left": minutes,
            "deferred": any(not v["ready"] and v["state"] == "queued" and "15:50" in (v["detail"] or "") for v in view.values()),
            "left_index": {k: v for k, v in left.items() if k in set(keys)}}


@app.post("/api/instruments/match", tags=["system"])
def instruments_match(text: str = Body(..., embed=True), db: Session = Depends(get_db)):
    """Match pasted symbols or ISINs to Upstox instruments, ready to add to the stock list."""
    wanted = indices.parse_pasted(text)
    if not wanted:
        raise HTTPException(400, "Type or paste at least one symbol.")
    if len(wanted) > 600:
        raise HTTPException(400, "That is more than 600 symbols. Add them in smaller groups.")
    rows = indices.match(db, wanted, set(universe(db)))
    return {"index": "Pasted symbols", "source": None, "count": len(rows), "rows": rows}


@app.get("/api/jobs", tags=["system"])
def jobs_list(limit: int = Query(30, le=200), db: Session = Depends(get_db)):
    live_ids = set(job_runner.RUNNING.values())
    return [{**row(j), "can_stop": j.id in live_ids, "stopping": j.id in job_runner.STOP}
            for j in db.scalars(select(Job).order_by(Job.id.desc()).limit(limit)).all()]


@app.post("/api/jobs/{job_id}/stop", tags=["system"])
def job_stop(job_id: int, db: Session = Depends(get_db)):
    """Ask a running job to stop. It finishes the instruments already in progress and starts no more;
    what was done is kept. Backtests have their own Cancel button."""
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "No such job")
    if job.status != "running":
        raise HTTPException(400, f"Job {job_id} is not running (it is {job.status}).")
    if not job_runner.request_stop(job_id):
        job.status, job.error, job.ended_at = "stopped", job_runner.RESTART_NOTE, data_sync.now_ist()
        db.commit()
        return {"job_id": job_id, "stopping": False, "status": "stopped",
                "note": "This job was not running in this app any more (left over from before a restart); it is closed now."}
    return {"job_id": job_id, "stopping": True, "note": "Stops after the instruments already in progress."}


@app.post("/api/alerts/test", tags=["system"])
async def alerts_test():
    ok, detail = await telegram.send("Zone scanner: test alert. Telegram is set up correctly.")
    if not ok:
        raise HTTPException(400, detail)
    return {"sent": True}


def rebuild_work(keys: list[str]):
    """Job body: for each stock, clear its zones, plans and rejections and scan the stored candles again."""
    def clear(key: str):
        with SessionLocal() as own:
            scanner.clear_key(own, key)

    async def work(d, report):
        async def one(key: str):
            await asyncio.to_thread(clear, key)
            await scanpool.scan(key, True)          # several stocks at once on MySQL (scan workers)
            with SessionLocal() as own:
                status.mark(own, key, "ready")
        await jobs.each_instrument(keys, one, report, "instruments rebuilt")
        with SessionLocal() as own:
            settings_store.put(own, "zones_built_with", ZONE_BUILD)
    return work


async def rebuild_after_upgrade():
    """Once after installing the body size order: every zone is found again with it, stock by stock.
    Unlike a rules change this keeps pending paper orders and positions (a zone that is gone leaves its order
    to the usual 'zone gone' handling)."""
    with SessionLocal() as db:
        keys = universe(db)
    if not keys:
        with SessionLocal() as db:
            settings_store.put(db, "zones_built_with", ZONE_BUILD)
        return
    await run_job("rebuild zones", rebuild_work(keys))


@app.post("/api/rebuild/zones", tags=["scan"])
async def scan_rebuild(db: Session = Depends(get_db)):
    """Clear all zones, plans and rejections for the stock list and scan the stored candles again.
    Use it after changing thresholds. Candles are kept; paper positions are kept."""
    keys = universe(db)
    return {"job_id": start_job("rebuild zones", rebuild_work(keys)), "symbols": len(keys)}


# ---------------------------------------------------------------- replay (2)
@app.post("/api/replay/start", tags=["replay"])
def replay_start(symbol: str = Body(...), timeframe: str = Body("1d"), start: datetime = Body(...),
                 db: Session = Depends(get_db)):
    """Start a replay session from a date. Runs on stored candles in a separate copy of the engine."""
    if timeframe not in config.TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {config.TIMEFRAMES}")
    try:
        session = ReplaySession(db, resolve(db, symbol), timeframe, start)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"session_id": session.id, "remaining": session.remaining}


@app.websocket("/ws/replay/{session_id}")
async def replay_ws(ws: WebSocket, session_id: str):
    """Commands: {"cmd": "play", "speed": bars per second}, "pause", "step", "next_event"."""
    await ws.accept()
    session = SESSIONS.get(session_id)
    if session is None:
        await ws.send_json({"type": "error", "message": "Replay session not found. Start a new one."})
        await ws.close()
        return
    await ws.send_json(session.init_payload())
    playing, delay = False, 0.5
    try:
        while True:
            send = 0
            try:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=delay if playing else None)
                cmd = msg.get("cmd")
                if cmd == "play":
                    playing, delay = True, 1 / max(0.5, min(60, float(msg.get("speed", 2))))
                elif cmd == "pause":
                    playing = False
                elif cmd == "step":
                    playing, send = False, 1
                elif cmd == "next_event":
                    playing, send = False, -1
            except asyncio.TimeoutError:
                send = 1
            while send:
                bar = session.next_bar()
                if bar is None:
                    playing = False
                    await ws.send_json({"type": "end"})
                    break
                await ws.send_json(bar)
                send = 0 if send == 1 or bar["events"] else send
    except WebSocketDisconnect:
        pass
    finally:
        SESSIONS.pop(session_id, None)


# ---------------------------------------------------------------- backtest (5)
def _new_backtest(db: Session, symbols, modes: list[str], start: date, end: date, min_score: float | None, cost_pct: float,
                  entry_plan: str) -> BacktestRun:
    """Check the inputs and save a new date-range backtest run (not started)."""
    keys = _keys(db, symbols)
    modes = [m.upper() for m in modes]
    if not modes or any(m not in config.MODES for m in modes):
        raise HTTPException(400, f"Modes must be chosen from {list(config.MODES)}")
    if entry_plan not in bt.ENTRY_PLANS:
        raise HTTPException(400, f"entry_plan must be one of {list(bt.ENTRY_PLANS)}")
    if not keys:
        raise HTTPException(400, "No instruments chosen.")
    if end < start:
        raise HTTPException(400, "The end date is before the start date.")
    have = {(k, tf) for k, tf in db.execute(select(Candle.instrument_key, Candle.timeframe).distinct())}
    missing = sorted({f"{k} {tf}" for k in keys for m in modes for tf in config.MODES[m] if (k, tf) not in have})
    if missing:
        raise HTTPException(400, "No candles stored for: " + ", ".join(missing[:8]) + ". Sync them from the Data page first.")
    run = BacktestRun(status="running", created_at=data_sync.now_ist(), progress="starting",
                      settings={"symbols": keys, "modes": modes, "start": str(start), "end": str(end),
                                "min_score": min_score if min_score is not None else settings_store.get(db, "min_score"),
                                "cost_pct": cost_pct, "entry_plan": entry_plan})
    db.add(run)
    db.commit()
    return run


@app.post("/api/backtest/run", tags=["backtest"])
async def backtest_run(symbols: list[str] | str = Body("all"), modes: list[str] = Body(["DAILY"]),
                       start: date = Body(...), end: date = Body(...), min_score: float | None = Body(None),
                       cost_pct: float = Body(0.05), entry_plan: str = Body("rule"), db: Session = Depends(get_db)):
    """Start a backtest on stored candles. modes are GTF analysis modes (each brings its own HTF, ITF and LTF).
    entry_plan is rule (the entry the trade score takes), type1, type2 or type3. cost_pct is charged on each side of a trade."""
    run = _new_backtest(db, symbols, modes, start, end, min_score, cost_pct, entry_plan)
    asyncio.get_running_loop().create_task(asyncio.to_thread(bt.execute, run.id))
    return {"run_id": run.id}


def _run_head(r: BacktestRun) -> dict:
    s = r.summary or {}
    return {"id": r.id, "status": r.status, "progress": r.progress, "error": r.error, "created_at": r.created_at,
            "ended_at": r.ended_at, "settings": r.settings,
            "headline": {k: s.get(k) for k in ("trades", "win_rate", "expectancy", "profit_factor", "max_drawdown_r", "total_r")}}


@app.get("/api/backtest/runs", tags=["backtest"])
def backtest_runs(db: Session = Depends(get_db)):
    return [_run_head(r) for r in db.scalars(select(BacktestRun).order_by(BacktestRun.id.desc()).limit(100)).all() if not _is_scan(r)][:50]


@app.get("/api/backtest/{run_id}", tags=["backtest"])
def backtest_get(run_id: int, db: Session = Depends(get_db)):
    r = db.get(BacktestRun, run_id)
    if not r:
        raise HTTPException(404, "No such backtest run")
    trades = db.scalars(select(BacktestTrade).where(BacktestTrade.run_id == run_id).order_by(BacktestTrade.entry_ts)).all()
    return {**_run_head(r), "summary": r.summary, "trades": [row(t) for t in trades]}


@app.post("/api/backtest/{run_id}/cancel", tags=["backtest"])
def backtest_cancel(run_id: int, db: Session = Depends(get_db)):
    r = db.get(BacktestRun, run_id)
    if not r:
        raise HTTPException(404, "No such backtest run")
    if r.status == "running":
        bt.CANCEL.add(run_id)
    return {"id": run_id, "status": r.status}


@app.get("/api/backtest/{run_id}/export", tags=["backtest"])
def backtest_export(run_id: int, db: Session = Depends(get_db)):
    trades = db.scalars(select(BacktestTrade).where(BacktestTrade.run_id == run_id).order_by(BacktestTrade.entry_ts)).all()
    if not trades:
        raise HTTPException(404, "This run has no trades to export.")
    cols = [c.name for c in BacktestTrade.__table__.columns if c.name not in ("id", "run_id")]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for t in trades:
        w.writerow([getattr(t, c) for c in cols])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="backtest_{run_id}.csv"'})


@app.delete("/api/backtest/{run_id}", tags=["backtest"])
def backtest_delete(run_id: int, db: Session = Depends(get_db)):
    """Delete a finished backtest run and its trades. A run still going must be cancelled first.
    Saved scan-date checks are deleted with DELETE /api/scancheck/{id}."""
    r = db.get(BacktestRun, run_id)
    if not r or _is_scan(r):
        raise HTTPException(404, "No such backtest run")
    if r.status == "running":
        raise HTTPException(400, "This run is still going. Cancel it first.")
    db.execute(delete(BacktestTrade).where(BacktestTrade.run_id == run_id))
    db.delete(r)
    db.commit()
    return {"deleted": run_id}


def _csv(rows: list[list], header: list[str], filename: str) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    m = int(seconds // 60)
    d, rest = divmod(m, 1440)
    h, m = divmod(rest, 60)
    return (f"{d}d " if d else "") + f"{h}h {m:02d}m"


PAPER_CSV = ["id", "symbol", "mode", "timeframe", "side", "quantity", "entry_type", "signal_ts", "placed_at", "waited", "fill_ts",
             "fill_price", "first_stop", "stop", "target", "exit_ts", "exit_price", "exit_reason", "duration", "pnl", "charges",
             "pnl_after_charges", "result", "result_r", "stop_moves", "trail_method", "kind", "label"]


@app.get("/api/paper/export", tags=["paper"])
def paper_export(db: Session = Depends(get_db)):
    """Closed paper trades (not reset ones) as CSV, newest first. Times are IST, as stored. stop is the stop at the
    exit; first_stop the one the trade was filled with (they differ when a trailing stop moved it)."""
    trades = db.scalars(select(PaperTrade).where(PaperTrade.exit_ts.isnot(None), PaperTrade.archived.isnot(True))
                        .order_by(PaperTrade.exit_ts.desc())).all()
    keys = {t.instrument_key for t in trades}
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all()) if keys else {}
    rows = []
    info = _order_info(db, {t.order_id for t in trades if t.order_id})
    th = settings_store.thresholds(db, "1d")
    for t in trades:
        st = t.trail or {}
        extra = row(t)
        _add_times(extra, info.get(t.order_id, {}), th)
        values = {"symbol": t.label or names.get(t.instrument_key) or t.instrument_key.split("|")[-1],
                  "duration": _duration((t.exit_ts - t.fill_ts).total_seconds() if t.fill_ts else None),
                  "waited": _duration(extra.get("waited_s")), "mode": extra.get("mode"), "entry_type": extra.get("entry_type"),
                  "signal_ts": extra.get("signal_ts"), "placed_at": extra.get("placed_at"), "charges": extra.get("charges"),
                  "pnl_after_charges": extra.get("pnl_after_charges"),
                  "first_stop": st.get("first_stop", t.stop), "stop_moves": st.get("moves", 0), "trail_method": st.get("trail_method", "off")}
        rows.append([values[c] if c in values else getattr(t, c, None) for c in PAPER_CSV])
    return _csv(rows, PAPER_CSV, "paper_trades.csv")


# ---------------------------------------------------------------- option paper
OPT_SETTINGS = ("opt_paper_capital", "opt_paper_risk_pct", "opt_lot_mode", "opt_fixed_lots", "opt_max_risk", "opt_strike_rule",
                "opt_mode_delta", "opt_days_rule", "opt_mode_min_days", "opt_min_days", "opt_max_premium_pct", "opt_auto",
                "opt_auto_min_score", "opt_auto_min_htf", "opt_auto_closed", "opt_expiry_close", "opt_premium_stop_pct")
PREVIEW_LIMIT = 20          # plans in one preview request (the page asks a few at a time)


@app.get("/api/option-paper/positions", tags=["option paper"])
def option_paper_positions(db: Session = Depends(get_db)):
    """The option paper account: the figures, the signals that can be traded, pending orders, open positions and closed
    trades (the last 200), with the live prices of the stocks and the options."""
    now = data_sync.now_ist()
    rows = db.scalars(select(OptionPaperTrade).where(OptionPaperTrade.archived.isnot(True))
                      .order_by(OptionPaperTrade.id.desc()).limit(400)).all()
    th = optionpaper._th(db)
    views = [optionpaper.view(t, now, th) for t in rows]
    _fill_option_htf(db, views)
    pending = [v for v in views if v["status"] == "pending"]
    opened = [v for v in views if v["status"] == "open"]
    closed = sorted([v for v in views if v["status"] in ("closed", "cancelled")], key=lambda v: v["exit_ts"] or v["created_at"] or now, reverse=True)[:200]
    bal = optionpaper.balance(db)
    used = optionpaper.in_positions(db)
    taken = {(t.zone_id, t.mode) for t in rows if t.status in optionpaper.OPEN_STATES}
    keys = set()
    signals = []
    watched = live.watch_rows(db)
    has_options = optionpaper.option_stocks(db, {z.instrument_key for z, _ in watched}, now.date())
    for z, p in watched:
        if z.instrument_key not in has_options:          # only stocks with options are shown here
            continue
        keys.add(z.instrument_key)
        htf_s, _ = live.plan_scores(z, p)
        signals.append({"plan_id": p.id, "zone_id": z.id, "instrument_key": z.instrument_key, "mode": p.mode, "timeframe": z.timeframe,
                        "signal": "BUY" if z.side == "demand" else "SELL", "score": z.score, "htf_score": htf_s, "entry_type": p.entry_type or "TYPE_1",
                        "entry": p.entry, "stop": p.stop, "target": p.target, "pattern": z.label, "placed": (z.id, p.mode) in taken,
                        "price": live.state["prices"].get(z.instrument_key)})
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all()) if keys else {}
    for x in signals:
        x["symbol"] = names.get(x["instrument_key"]) or x["instrument_key"].split("|")[-1]
    signals.sort(key=lambda x: (x["placed"], -(x["score"] or 0), x["symbol"]))
    return {"now": now, "market_open": live.market_open(now), "settings": {k: settings_store.get(db, k) for k in OPT_SETTINGS},
            "mode_tables": {"delta": {**optionpaper.MODE_DELTA, **(settings_store.get(db, "opt_mode_delta") or {})},
                            "min_days": {**optionpaper.MODE_MIN_DAYS, **(settings_store.get(db, "opt_mode_min_days") or {})}},
            "summary": {"capital": float(settings_store.get(db, "opt_paper_capital")), "balance": round(bal, 2), "in_positions": round(used, 2),
                        "free": round(bal - used, 2), "open_pnl": round(sum(v["open_pnl"] or 0 for v in opened), 2),
                        "closed_pnl": round(sum(v["pnl_after"] or 0 for v in closed if v["status"] == "closed"), 2),
                        "wins": sum(1 for v in closed if v["status"] == "closed" and (v["pnl_after"] or 0) > 0),
                        "trades": sum(1 for v in closed if v["status"] == "closed")},
            "signals": signals, "pending": pending, "open": opened, "closed": closed}


@app.get("/api/option-paper/previews", tags=["option paper"])
async def option_paper_previews(plan_ids: str = "", db: Session = Depends(get_db)):
    """For the plans asked (comma-separated ids; the page asks a few at a time): the option each would get now:
    expiry, strike, premium, estimated premiums at the stock's entry, stop and target, lots, cost and risk, or why it
    would be skipped. From the option chain, at most every 15 minutes a plan."""
    try:
        ids = [int(x) for x in plan_ids.split(",") if x.strip()][:PREVIEW_LIMIT]
    except ValueError:
        raise HTTPException(400, "plan_ids must be numbers separated by commas.")
    plans = [p for p in (db.get(TradePlan, i) for i in ids) if p is not None]
    got = await optionpaper.previews(db, client, plans, data_sync.now_ist(), live.state["prices"])
    return {str(k): v for k, v in got.items()}


def _fill_option_htf(db: Session, views: list[dict]) -> None:
    """Orders placed before the HTF score was saved with them: worked out from their plan."""
    from types import SimpleNamespace
    need = {v["plan_id"] for v in views if v.get("htf_score") is None and v.get("plan_id")}
    if not need:
        return
    ctx = dict(db.execute(select(TradePlan.id, TradePlan.context).where(TradePlan.id.in_(need))).all())
    for v in views:
        if v.get("htf_score") is None and v.get("plan_id") in ctx:
            v["htf_score"] = live.plan_scores(SimpleNamespace(side="demand" if v["signal"] == "BUY" else "supply", score=v.get("score")),
                                              SimpleNamespace(context=ctx[v["plan_id"]]))[0]


@app.get("/api/option-paper/{trade_id}/detail", tags=["option paper"])
def option_paper_detail(trade_id: int, db: Session = Depends(get_db)):
    """One option order or position for the chart popup: the trade, its zone (for the chart), its plan's mode and
    scores, and the option's estimated premium at the stock's entry, stop and target."""
    t = db.get(OptionPaperTrade, trade_id)
    if t is None:
        raise HTTPException(404, "No such option order or position.")
    v = optionpaper.view(t, data_sync.now_ist(), optionpaper._th(db))
    _fill_option_htf(db, [v])
    z = db.get(Zone, t.zone_id) if t.zone_id else None
    zone = None if z is None else {"timeframe": z.timeframe, "side": z.side, "pattern": z.pattern, "proximal": z.proximal, "distal": z.distal,
                                   "created_ts": z.created_ts, "base_start_ts": getattr(z, "base_start_ts", None), "status": z.status}
    return {"trade": v, "zone": zone, "price": live.state["prices"].get(t.underlying_key), "premium": live.state["prices"].get(t.option_key)}


@app.get("/api/option-paper/{trade_id}/candles", tags=["option paper"])
async def option_paper_candles(trade_id: int, tf: str = "5m", db: Session = Depends(get_db)):
    """The traded option's own real candles (1m, 5m or 15m) for the chart popup, with the forming candle last.
    Fetched from Upstox only when the chart is opened, then saved; an expired contract needs Upstox Plus."""
    t = db.get(OptionPaperTrade, trade_id)
    if t is None:
        raise HTTPException(404, "No such option order or position.")
    from .sim import optioncandles
    out = await optioncandles.candles(db, client, t, tf, data_sync.now_ist())
    out["premium"] = live.state["prices"].get(t.option_key)
    out["option_key"] = t.option_key
    return out


@app.post("/api/option-paper/place", tags=["option paper"])
async def option_paper_place(body: dict = Body(...), db: Session = Depends(get_db)):
    """Choose the option for one watched plan (call on BUY, put on SELL) and place it as a pending order."""
    plan = db.get(TradePlan, int(body.get("plan_id") or 0))
    if plan is None:
        raise HTTPException(404, "No such plan. Refresh the page: the scan may have replaced it.")
    zone = db.get(Zone, plan.zone_id)
    got = await optionpaper.place(db, client, plan, data_sync.now_ist(), live.state["prices"].get(zone.instrument_key) if zone else None)
    if "skipped" in got:
        raise HTTPException(400, got["skipped"])
    await live.hub.broadcast({"type": "option-paper", "event": "order placed"})
    return optionpaper.view(got["placed"], data_sync.now_ist())


@app.post("/api/option-paper/auto/run", tags=["option paper"])
async def option_paper_auto_run(db: Session = Depends(get_db)):
    """Option orders now for every watched plan at or above the automatic score (from the last saved scan)."""
    out = await optionpaper.auto_place(db, client, live.watch_rows(db), data_sync.now_ist(), live.state["prices"], force=True)
    if out["placed"]:
        await live.hub.broadcast({"type": "option-paper", "event": "order placed"})
    return out


@app.post("/api/option-paper/{trade_id}/close", tags=["option paper"])
async def option_paper_close(trade_id: int, body: dict | None = Body(None), db: Session = Depends(get_db)):
    """Cancel a pending order, or close an open position at the option's last price (or the price given)."""
    price = (body or {}).get("price")
    try:
        t = optionpaper.close_now(db, trade_id, data_sync.now_ist(), float(price) if price not in (None, "") else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    await live.hub.broadcast({"type": "option-paper", "event": "closed"})
    return optionpaper.view(t, data_sync.now_ist())


@app.post("/api/option-paper/{trade_id}/trail", tags=["option paper"])
async def option_paper_trail(trade_id: int, db: Session = Depends(get_db)):
    """Apply the trailing stop of Settings (lock or step, on the stock's price) to an open option position."""
    try:
        t = optionpaper.apply_trailing(db, trade_id, data_sync.now_ist())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    await live.hub.broadcast({"type": "option-paper", "event": "trailing applied"})
    return optionpaper.view(t, data_sync.now_ist(), optionpaper._th(db))


@app.post("/api/option-paper/reset", tags=["option paper"])
def option_paper_reset(db: Session = Depends(get_db)):
    """Start the option paper account again: every order and trade is archived (kept in the database, not shown)."""
    return {"archived": optionpaper.reset(db)}


OPT_CSV = ["id", "symbol", "option_label", "mode", "timeframe", "signal", "score", "entry_type", "strike_rule", "lots", "quantity",
           "created_at", "fill_ts", "fill_premium", "fill_spot", "exit_ts", "exit_premium", "exit_spot", "exit_reason", "duration",
           "entry", "first_stop", "stop", "target", "risk_amount", "pnl", "charges", "pnl_after", "result_r"]


@app.get("/api/option-paper/export", tags=["option paper"])
def option_paper_export(db: Session = Depends(get_db)):
    """Closed option paper trades as CSV, newest first. Times are IST."""
    now = data_sync.now_ist()
    rows = db.scalars(select(OptionPaperTrade).where(OptionPaperTrade.status == "closed", OptionPaperTrade.archived.isnot(True))
                      .order_by(OptionPaperTrade.exit_ts.desc())).all()
    out = []
    for t in rows:
        v = optionpaper.view(t, now)
        v["duration"] = _duration(v["open_s"])
        out.append([v.get(c) for c in OPT_CSV])
    return _csv(out, OPT_CSV, "option_paper_trades.csv")


# ---------------------------------------------------------------- option backtest
@app.post("/api/option-backtest/run", tags=["option backtest"])
async def option_backtest_run(source_run_id: int = Body(..., embed=True), source: str = Body("auto", embed=True),
                              db: Session = Depends(get_db)):
    """Replay a finished stock backtest with options. source: auto (real past option prices where Upstox has them,
    else estimated), real (only real prices; Upstox Plus) or estimate (Black-Scholes from the stock's candles)."""
    if source not in optionbacktest.SOURCES:
        raise HTTPException(400, f"source must be one of {list(optionbacktest.SOURCES)}.")
    src = db.get(BacktestRun, source_run_id)
    if src is None:
        raise HTTPException(404, "No such stock backtest or scan-date check.")
    if src.status != "done":
        raise HTTPException(400, "That backtest has not finished. Choose a finished one.")
    n = len(optionbacktest.source_trades(db, src))
    if not n:
        raise HTTPException(400, "That one has no entered trades to replay.")
    run = OptionBacktestRun(source_run_id=source_run_id, status="running", progress=f"0 of {n} trades", created_at=data_sync.now_ist(),
                            settings={"source": source, "source_run": _run_head(src)["settings"], "kind": "scan" if _is_scan(src) else "range",
                                      "strike_rule": settings_store.get(db, "opt_strike_rule"), "lot_mode": settings_store.get(db, "opt_lot_mode"),
                                      "fixed_lots": settings_store.get(db, "opt_fixed_lots")})
    db.add(run)
    db.commit()
    asyncio.get_running_loop().create_task(optionbacktest.execute(run.id, client, data_sync.now_ist().date()))
    return {"run_id": run.id}


@app.post("/api/option-backtest/start", tags=["option backtest"])
async def option_backtest_start(symbols: list[str] | str = Body("all"), modes: list[str] = Body(["DAILY"]), start: date = Body(...),
                                end: date = Body(...), source: str = Body("auto"), cost_pct: float = Body(0.05),
                                min_score: float | None = Body(None), db: Session = Depends(get_db)):
    """One button: a date-range stock backtest (stocks, modes, from, to) and then its option replay."""
    if source not in optionbacktest.SOURCES:
        raise HTTPException(400, f"source must be one of {list(optionbacktest.SOURCES)}.")
    stock = _new_backtest(db, symbols, modes, start, end, min_score, cost_pct, "rule")
    run = OptionBacktestRun(source_run_id=stock.id, status="running", progress="stock backtest: starting", created_at=data_sync.now_ist(),
                            settings={"source": source, "source_run": stock.settings, "kind": "range",
                                      "strike_rule": settings_store.get(db, "opt_strike_rule"), "lot_mode": settings_store.get(db, "opt_lot_mode"),
                                      "fixed_lots": settings_store.get(db, "opt_fixed_lots")})
    db.add(run)
    db.commit()
    asyncio.get_running_loop().create_task(optionbacktest.run_after_stock_backtest(stock.id, run.id, client, data_sync.now_ist().date()))
    return {"run_id": run.id, "stock_run_id": stock.id}


def _obt_head(r: OptionBacktestRun) -> dict:
    return {"id": r.id, "source_run_id": r.source_run_id, "status": r.status, "progress": r.progress, "error": r.error,
            "created_at": r.created_at, "ended_at": r.ended_at, "settings": r.settings, "summary": r.summary}


@app.get("/api/option-backtest/runs", tags=["option backtest"])
def option_backtest_runs(db: Session = Depends(get_db)):
    """The option backtests (newest first) and the finished stock backtests they can be made from."""
    runs = db.scalars(select(OptionBacktestRun).order_by(OptionBacktestRun.id.desc()).limit(50)).all()
    done = db.scalars(select(BacktestRun).where(BacktestRun.status == "done").order_by(BacktestRun.id.desc()).limit(150)).all()
    stock = [_run_head(r) for r in done if not _is_scan(r)][:50]
    checks = [{"id": r.id, "created_at": r.created_at, "mode": r.settings.get("mode"), "scan_date": r.settings.get("scan_date"),
               "stocks": len(r.settings.get("symbols") or []),
               "entered": sum(v.get("entered", 0) for v in ((r.summary or {}).get("summary") or {}).values() if isinstance(v, dict))}
              for r in done if _is_scan(r)][:50]
    return {"runs": [_obt_head(r) for r in runs], "stock_runs": stock, "scan_checks": checks}


@app.get("/api/option-backtest/{run_id}", tags=["option backtest"])
def option_backtest_get(run_id: int, db: Session = Depends(get_db)):
    r = db.get(OptionBacktestRun, run_id)
    if r is None:
        raise HTTPException(404, "No such option backtest.")
    trades = db.scalars(select(OptionBacktestTrade).where(OptionBacktestTrade.run_id == run_id).order_by(OptionBacktestTrade.entry_ts)).all()
    return {**_obt_head(r), "trades": [row(t) for t in trades]}


@app.post("/api/option-backtest/{run_id}/cancel", tags=["option backtest"])
def option_backtest_cancel(run_id: int, db: Session = Depends(get_db)):
    r = db.get(OptionBacktestRun, run_id)
    if r is None:
        raise HTTPException(404, "No such option backtest.")
    if r.status == "running":
        optionbacktest.CANCEL.add(run_id)
    return {"id": run_id, "status": r.status}


@app.delete("/api/option-backtest/{run_id}", tags=["option backtest"])
def option_backtest_delete(run_id: int, db: Session = Depends(get_db)):
    r = db.get(OptionBacktestRun, run_id)
    if r is None:
        raise HTTPException(404, "No such option backtest.")
    if r.status == "running":
        raise HTTPException(400, "Cancel the run first.")
    db.query(OptionBacktestTrade).filter(OptionBacktestTrade.run_id == run_id).delete()
    db.delete(r)
    db.commit()
    return {"deleted": run_id}


@app.get("/api/option-backtest/{run_id}/export", tags=["option backtest"])
def option_backtest_export(run_id: int, db: Session = Depends(get_db)):
    """The option backtest's trades as CSV (skipped ones too, with the reason). Times are IST."""
    trades = db.scalars(select(OptionBacktestTrade).where(OptionBacktestTrade.run_id == run_id).order_by(OptionBacktestTrade.entry_ts)).all()
    if not trades:
        raise HTTPException(404, "This run has no trades to export.")
    cols = [c.name for c in OptionBacktestTrade.__table__.columns if c.name not in ("id", "run_id")]
    return _csv([[getattr(t, c) for c in cols] for t in trades], cols, f"option_backtest_{run_id}.csv")


SCAN_CSV = ["stock", "instrument_key", "mode", "scan_date", "price", "signal", "score", "zone_type", "reason", "curve", "itf_trend",
            "ltf_zone", "entry_type", "status", "note", "entry_ts", "entry", "stop", "target", "exit_ts", "exit_price", "result_r",
            "stop_moves", "final_stop"]


@app.get("/api/scancheck/{check_id}/export", tags=["backtest"])
def scan_check_export(check_id: int, db: Session = Depends(get_db)):
    """One saved scan-date check as CSV: one line per stock and entry type, as the report shows it."""
    r = db.get(BacktestRun, check_id)
    if not r or not _is_scan(r):
        raise HTTPException(404, "No such saved check")
    rows = []
    for x in (r.summary or {}).get("rows", []):
        s, z = x.get("signal") or {}, x.get("ltf_zone")
        zone = f"{z.get('proximal')} to {z.get('distal')}" if z else ""
        for name, o in (x.get("outcomes") or {}).items():
            rows.append([x.get("symbol"), x.get("instrument_key"), x.get("mode"), x.get("scan_date"), x.get("cmp"), s.get("signal"),
                         s.get("score"), s.get("zone_type"), s.get("reason"), x.get("curve"), x.get("itf_trend"), zone, name,
                         o.get("status"), o.get("note"), o.get("entry_ts"), o.get("entry"), o.get("stop"), o.get("target"),
                         o.get("exit_ts"), o.get("exit_price"), o.get("result_r"), o.get("stop_moves"), o.get("final_stop")])
    return _csv(rows, SCAN_CSV, f"scan_check_{check_id}.csv")


# ---------------------------------------------------------------- live (3)
ALERT_TYPES = ("alert_approaching", "alert_triggered")


@app.get("/api/live/feed", tags=["live"])
def live_feed():
    """The live price feed in one small answer, for the badge in every page's header: market open, the last price
    round and its age, and any error."""
    now = data_sync.now_ist()
    f = live.feed_status(now)
    last = f["last_poll"]
    return {"now": now, "market_open": live.market_open(now), "last_poll": last, "error": f["error"],
            "age_s": round((now - last).total_seconds()) if last else None, "stale": f["stale"], "pages": len(live.hub.clients),
            "phase": f.get("phase"), "db_skipped": f.get("db_skipped", 0), "api_calls": {g: t.used() for g, t in client.throttles.items()},
            "location": live.state.get("location")}


@app.get("/api/live/status", tags=["live"])
def live_status(mode: str = "DAILY", db: Session = Depends(get_db)):
    """Everything the scanner page shows around the table: market and feed state, what each index says in the
    chosen mode (curve, trends and trade side), the last alerts, the last scan time and the next bar close."""
    now = data_sync.now_ist()
    mode = mode.upper() if mode.upper() in config.MODES else "DAILY"
    ltf = config.MODES[mode][2]
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol)
                            .where(Instrument.instrument_key.in_(universe(db)))).all())
    bias = []
    for key in universe(db):
        if "_INDEX|" not in key:
            continue
        price = live.state["prices"].get(key)
        if price is None:
            last = data_sync.load_candles(db, key, ltf, last=1)
            price = float(last["close"].iloc[-1]) if not last.empty else None
        row_ = {"instrument_key": key, "symbol": names.get(key) or key.split("|")[-1], "price": price,
                "curve": None, "itf_trend": None, "htf_trend": None, "market_state": None, "side": "NONE"}
        saved = db.get(ModeResult, (key, mode))       # what the last scan said: read, never worked out here
        if saved is not None and saved.data:
            d = saved.data
            row_.update(curve=d.get("curve"), itf_trend=d.get("itf_trend"), htf_trend=d.get("htf_trend"),
                        market_state=d.get("market_state"), side=d.get("trade_side") or "NONE")
        elif price is not None:
            ctx = plans.mode_context(db, key, mode, price, now)
            row_.update({k: ctx[k] for k in ("curve", "itf_trend", "htf_trend", "market_state", "side")})
        bias.append(row_)
    alert_zone_ids = select(ZoneEvent.zone_id).where(ZoneEvent.event_type.in_(ALERT_TYPES))
    events = db.execute(select(ZoneEvent, Zone).join(Zone, Zone.id == ZoneEvent.zone_id).where(
        ZoneEvent.event_type.in_(ALERT_TYPES) | (ZoneEvent.event_type.in_(("violated", "consumed", "entry2", "entry3")) & ZoneEvent.zone_id.in_(alert_zone_ids)))
        .order_by(ZoneEvent.ts.desc(), ZoneEvent.id.desc()).limit(20)).all()
    alerts = [{"time": e.ts, "alert": e.event_type.replace("alert_", ""), "zone_id": z.id, "instrument_key": z.instrument_key,
               "symbol": names.get(z.instrument_key) or z.instrument_key.split("|")[-1], "timeframe": z.timeframe,
               "side": z.side, "price": e.price, "proximal": z.proximal} for e, z in events]
    return {"now": now, "market_open": live.market_open(now), "has_token": bool(current_token()),
            "scheduler": app.state.scheduler is not None, "feed": live.feed_status(now), "last_scan": live.state["last_scan"],
            "next_bar_close": live.next_bar_close(now), "bias_mode": mode, "bias": bias, "alerts": alerts,
            "approach_pct": settings_store.get(db, "approach_pct"), "modes": {m: list(v) for m, v in config.MODES.items()},
            "prices": live.state["prices"]}


@app.post("/api/feed/reconnect", tags=["live"])
async def feed_reconnect():
    """Restart the live price poller."""
    live.start_poller(client)
    return {"running": True}


@app.websocket("/ws/live")
async def live_ws(ws: WebSocket):
    """Pushes prices, alerts and scan notices to the pages."""
    await ws.accept()
    live.hub.clients.add(ws)
    try:
        if live.state["prices"]:
            await ws.send_json({"type": "prices", "data": live.state["prices"], "time": None})
        while True:
            await ws.receive_text()   # the page sends nothing; this just notices a disconnect
    except WebSocketDisconnect:
        pass
    finally:
        live.hub.clients.discard(ws)


# ---------------------------------------------------------------- paper trading (7)
def _paper_error(exc: ValueError):
    raise HTTPException(400, str(exc))


def _trade_view(t: PaperTrade, names: dict, ticks: dict | None = None, th: dict | None = None) -> dict:
    price = live.state["prices"].get(t.instrument_key)
    sign = 1 if t.side == "demand" else -1
    out = row(t)
    out.update(symbol=t.label or names.get(t.instrument_key) or t.instrument_key.split("|")[-1], price=price,
               open_pnl=round((price - t.fill_price) * sign * t.quantity, 2) if price is not None and t.exit_ts is None else None,
               tick=(ticks or {}).get(t.instrument_key) or DEFAULT_TICK)
    if t.exit_ts is None and t.kind != "option":
        out["trail_view"] = _trail_view(t, th or {})
    return out


DEFAULT_TICK = 0.05     # NSE equity tick, used until the instrument's own tick size is stored


def _trail_view(t: PaperTrade, th: dict) -> dict:
    """What the Paper page shows about an open position's stop: the stop locked so far in R and in rupees (before and
    after the NSE round-trip charges at the stop), and for the lock method the full step ladder."""
    st = t.trail or {}
    sign = 1 if t.side == "demand" else -1
    first_stop = float(st.get("first_stop", t.stop))
    risk = float(t.risk or abs(t.fill_price - first_stop)) or None
    gone = (float(t.stop) - float(t.fill_price)) * sign
    qty = int(t.quantity or 0)
    after = None
    if qty > 0:
        buy, sell = (t.fill_price, t.stop) if sign > 0 else (t.stop, t.fill_price)
        after = round(gone * qty - costs.round_trip(buy * qty, sell * qty, th), 2)
    view = {"method": st.get("trail_method") or "off", "moves": int(st.get("moves") or 0), "first_stop": first_stop, "risk": risk,
            "locked_r": round(gone / risk, 2) if risk else None, "locked_inr": round(gone * qty, 2), "locked_after_charges": after,
            "best": st.get("best"), "tf": st.get("tf"), "live": st.get("trail_tf") == "live"}
    if view["method"] == "lock" and st.get("first_target") is not None:
        view.update(trailing.ladder(t.side, t.fill_price, first_stop, float(st["first_target"]), st, t.stop, t.target, st.get("best")))
    return view


@app.post("/api/paper/orders", tags=["paper"])
async def paper_order(zone_id: int | None = Body(None), option_key: str | None = Body(None), label: str | None = Body(None),
                      lots: int = Body(1), mode: str | None = Body(None), db: Session = Depends(get_db)):
    """Create a pending paper order from a zone's current plan, or (with option_key) open a paper option
    position at the live premium. Nothing is sent to Upstox."""
    now = data_sync.now_ist()
    try:
        if option_key:
            price = (await client.ltp([option_key])).get(option_key)
            if not price:
                raise HTTPException(400, "Upstox returned no live price for this option, so it cannot be paper traded now.")
            return row(paper.open_option(db, option_key, label or option_key, price, lots, now))
        if zone_id is None:
            raise HTTPException(400, "Give a zone_id or an option_key.")
        order = paper.place(db, zone_id, now, mode)
    except ValueError as exc:
        _paper_error(exc)
    await live.hub.broadcast({"type": "paper", "event": "order placed"})
    return row(order)


@app.delete("/api/paper/orders/{order_id}", tags=["paper"])
def paper_cancel(order_id: int, db: Session = Depends(get_db)):
    try:
        return row(paper.cancel(db, order_id))
    except ValueError as exc:
        _paper_error(exc)


@app.post("/api/paper/auto/run", tags=["paper"])
async def paper_auto_run():
    """"Place automatic orders now": from the last saved scan (no download, no new scan), with the checks of automatic
    orders (fresh zone, score at least the auto score, the mode's best zone, no order yet). Works with the market open
    or closed. Returns the orders placed and the setups skipped with the reason."""
    now = data_sync.now_ist()

    def work() -> dict:
        with SessionLocal() as db:
            note = None if live.market_open(now) else jobs.closed_note(now)
            out = paper.auto_run(db, live.watch_rows(db), now, note)
            keys = {x["instrument_key"] for x in out["placed"] + out["skipped"]}
            names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all()) if keys else {}
            for x in out["placed"] + out["skipped"]:
                x["symbol"] = names.get(x["instrument_key"]) or x["instrument_key"].split("|")[-1]
            return {**out, "market_open": live.market_open(now)}
    out = await asyncio.to_thread(work)
    if out["placed"]:
        await live.hub.broadcast({"type": "paper", "event": "order placed"})
    return out


@app.get("/api/paper/positions", tags=["paper"])
def paper_positions(db: Session = Depends(get_db)):
    orders, opened = paper.live_orders(db), paper.open_trades(db)
    closed = db.scalars(select(PaperTrade).where(PaperTrade.exit_ts.isnot(None), PaperTrade.archived.isnot(True))
                        .order_by(PaperTrade.exit_ts.desc()).limit(200)).all()
    keys = {x.instrument_key for x in [*orders, *opened, *closed]}       # names of these instruments only
    found = db.execute(select(Instrument.instrument_key, Instrument.symbol, Instrument.tick_size).where(Instrument.instrument_key.in_(keys))).all() if keys else []
    names = {k: s for k, s, _ in found}
    ticks = {k: tk for k, _, tk in found if tk}
    zones = {z.id: z for z in db.scalars(select(Zone).where(Zone.id.in_({o.zone_id for o in orders})))} if orders else {}
    pending = [{**row(o), "symbol": names.get(o.instrument_key) or o.instrument_key.split("|")[-1], "tick": ticks.get(o.instrument_key) or DEFAULT_TICK,
                "price": live.state["prices"].get(o.instrument_key), "wait": _wait_status(o, zones.get(o.zone_id))} for o in orders]
    th = settings_store.thresholds(db, "1d")       # NSE charges, for "after charges"
    now = data_sync.now_ist()
    # The last stored close of each instrument on the page: shown when there is no live price (market closed, or the
    # app just started). Only for drawing; fills always come from live prices or new candles.
    last = _last_closes(db, {o.instrument_key for o in orders} | {t.instrument_key for t in opened if t.kind != "option"})
    for o in pending:
        o["last_close"], o["last_close_ts"] = last.get(o["instrument_key"], (None, None))
    open_rows = [_trade_view(t, names, ticks, th) for t in opened]
    for t in open_rows:
        t["last_close"], t["last_close_ts"] = last.get(t["instrument_key"], (None, None))
    closed_rows = [_trade_view(t, names, ticks, th) for t in closed]
    info = _order_info(db, {o.id for o in orders} | {t.order_id for t in [*opened, *closed] if t.order_id})
    for o in pending:
        o.update(info.get(o["id"], {}))
    for t in open_rows + closed_rows:
        _add_times(t, info.get(t.get("order_id"), {}), th)
    return {"pending": pending, "open": open_rows, "closed": closed_rows, "market_open": live.market_open(now), "now": now}


def _order_info(db: Session, order_ids: set) -> dict[int, dict]:
    """For each paper order: the mode of its plan, when the order was placed, when the plan's signal came, and the
    setup's two scores (HTF zone and LTF trade score)."""
    from types import SimpleNamespace
    order_ids = {i for i in order_ids if i}
    if not order_ids:
        return {}
    orders = db.execute(select(PaperOrder.id, PaperOrder.plan_id, PaperOrder.created_at, PaperOrder.entry_type, PaperOrder.side, PaperOrder.zone_id)
                        .where(PaperOrder.id.in_(order_ids))).all()
    plans = {pid: (mode, ts, ctx) for pid, mode, ts, ctx in db.execute(select(TradePlan.id, TradePlan.mode, TradePlan.created_ts, TradePlan.context)
                                                                        .where(TradePlan.id.in_({o[1] for o in orders}))).all()}
    zscore = dict(db.execute(select(Zone.id, Zone.score).where(Zone.id.in_({o[5] for o in orders if o[5]}))).all())
    out = {}
    for oid, pid, placed, etype, side, zid in orders:
        mode, signal, ctx = plans.get(pid, (None, None, None))
        htf, ltf = live.plan_scores(SimpleNamespace(side=side, score=zscore.get(zid)), SimpleNamespace(context=ctx)) if ctx or zid in zscore else (None, None)
        out[oid] = {"mode": mode, "placed_at": placed, "signal_ts": signal, "entry_type": etype or "TYPE_1",
                    "htf_score": htf, "ltf_score": ltf}
    return out


def _add_times(t: dict, info: dict, th: dict) -> None:
    """A position's mode and timeframe, how long its order waited for the fill, how long it has been (or was) open,
    and for a closed trade the NSE charges of the round trip (the profit or loss shown is before them)."""
    t["mode"], t["signal_ts"], t["placed_at"] = info.get("mode"), info.get("signal_ts"), info.get("placed_at")
    t["entry_type"] = info.get("entry_type")
    t["htf_score"], t["ltf_score"] = info.get("htf_score"), info.get("ltf_score")
    fill, placed, exit_ = t.get("fill_ts"), info.get("placed_at"), t.get("exit_ts")
    t["waited_s"] = (fill - placed).total_seconds() if fill and placed and fill >= placed else None
    end = exit_ or data_sync.now_ist()
    t["open_s"] = (end - fill).total_seconds() if fill else None
    if exit_ and t.get("kind") != "option" and t.get("quantity") and t.get("exit_price") is not None:
        qty, sign = int(t["quantity"]), 1 if t["side"] == "demand" else -1
        buy, sell = (t["fill_price"], t["exit_price"]) if sign > 0 else (t["exit_price"], t["fill_price"])
        t["charges"] = round(costs.round_trip(buy * qty, sell * qty, th), 2)
        t["pnl_after_charges"] = round((t.get("pnl") or 0) - t["charges"], 2)


def _last_closes(db: Session, keys: set[str]) -> dict[str, tuple[float, datetime]]:
    """The last stored close per instrument: the newest 5 minute candle, or the newest daily candle when there is none."""
    out = {}
    for key in keys:
        for tf in ("5m", "1d"):
            got = db.execute(select(Candle.close, Candle.ts).where(Candle.instrument_key == key, Candle.timeframe == tf)
                             .order_by(Candle.ts.desc()).limit(1)).first()
            if got is not None:
                ts = got[1] + timedelta(minutes=5) if tf == "5m" else got[1]     # a 5 minute candle closes 5 minutes after it opens
                out[key] = (float(got[0]), ts)
                break
    return out


def _wait_status(o: PaperOrder, z: Zone | None) -> str | None:
    """Entry types 2 and 3 do not fill on a touch: where the zone stands for their entry."""
    if (o.entry_type or "TYPE_1") == "TYPE_1":
        return None
    if z is not None and z.inside_armed:
        return "Armed: a candle closed inside the zone, the next candle can enter"
    if z is not None and z.in_visit:
        return "Price is in the zone: waits for a candle to close inside it"
    return "Waits for a candle to close inside the zone"


@app.patch("/api/paper/positions/{trade_id}", tags=["paper"])
def paper_edit(trade_id: int, stop: float | None = Body(None), target: float | None = Body(None), db: Session = Depends(get_db)):
    try:
        return row(paper.edit(db, trade_id, stop, target, data_sync.now_ist()))
    except ValueError as exc:
        _paper_error(exc)


@app.post("/api/paper/positions/{trade_id}/trail", tags=["paper"])
def paper_apply_trailing(trade_id: int, db: Session = Depends(get_db)):
    """Give an open zone position the trailing stop of the Settings page now, from its current stop and target."""
    try:
        return row(paper.apply_trailing(db, trade_id, data_sync.now_ist()))
    except ValueError as exc:
        _paper_error(exc)


@app.post("/api/paper/orders/{order_id}/enter", tags=["paper"])
async def paper_enter_now(order_id: int, db: Session = Depends(get_db)):
    """Fill a pending order now at the live market price (plus slippage), during market hours. Paper only."""
    now = data_sync.now_ist()
    o = db.get(PaperOrder, order_id)
    if not o or o.status != "pending":
        raise HTTPException(400, "No pending order with that id.")
    if not live.market_open(now):
        raise HTTPException(400, "The market is closed. Enter now works during market hours, 09:15 to 15:30 on trading days.")
    price = live.state["prices"].get(o.instrument_key)
    if price is None:
        price = (await client.ltp([o.instrument_key])).get(o.instrument_key)
    if price is None:
        raise HTTPException(400, "No live price is available for this instrument right now.")
    try:
        return row(paper.enter_now(db, order_id, float(price), now))
    except ValueError as exc:
        _paper_error(exc)


@app.get("/api/paper/detail", tags=["paper"])
def paper_detail(order_id: int | None = None, trade_id: int | None = None, db: Session = Depends(get_db)):
    """Everything about one paper order or trade, for the chart view on the Paper page: the order, the trade,
    its zone and the plan it came from."""
    trade = db.get(PaperTrade, trade_id) if trade_id else None
    order = db.get(PaperOrder, order_id) if order_id else (db.get(PaperOrder, trade.order_id) if trade and trade.order_id else None)
    if not order and not trade:
        raise HTTPException(404, "No paper order or trade with that id.")
    key = (trade or order).instrument_key
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key == key)).all())
    z = db.get(Zone, (trade or order).zone_id) if (trade or order).zone_id else None
    p = db.get(TradePlan, order.plan_id) if order and order.plan_id else None
    out = {"kind": "option" if trade and trade.kind == "option" else "trade" if trade else "order",
           "symbol": (trade.label if trade and trade.label else None) or names.get(key) or key.split("|")[-1], "instrument_key": key,
           "price": live.state["prices"].get(key), "order": row(order) if order else None, "trade": _trade_view(trade, names) if trade else None,
           "zone": row(z) if z else None, "plan": None}
    if p:
        c = p.context or {}
        out["plan"] = {"mode": p.mode, "entry_type": p.entry_type, "status": p.status, "version": p.version, "score": c.get("score"),
                       "label": c.get("label"), "curve": c.get("curve"), "itf_trend": c.get("itf_trend"), "htf_trend": c.get("htf_trend"),
                       "side": c.get("side"), "market_state": c.get("market_state"), "is_default": p.is_default,
                       "triggered_ts": p.triggered_ts, "plans": p.plans}
    return out


@app.post("/api/paper/positions/{trade_id}/close", tags=["paper"])
async def paper_close(trade_id: int, db: Session = Depends(get_db)):
    """Close at the live price, less the slippage setting. The price is fetched from Upstox now if the
    poller has none; without any live price the position cannot be closed."""
    t = db.get(PaperTrade, trade_id)
    if not t or t.exit_ts is not None:
        raise HTTPException(400, "No open position with that id.")
    price = live.state["prices"].get(t.instrument_key) if live.market_open(data_sync.now_ist()) else None
    if price is None:
        price = (await client.ltp([t.instrument_key])).get(t.instrument_key)
    if price is None:
        raise HTTPException(400, "No live price is available for this instrument right now.")
    return row(paper.manual_close(db, trade_id, price, data_sync.now_ist()))


@app.get("/api/paper/summary", tags=["paper"])
def paper_summary(db: Session = Depends(get_db)):
    return paper.summary(db, live.state["prices"])


@app.post("/api/paper/reset", tags=["paper"])
def paper_reset(db: Session = Depends(get_db)):
    """Archive every paper order and trade and start again from the starting capital."""
    return {"archived": paper.reset(db)}


# ---------------------------------------------------------------- options (2)
@app.get("/api/options/{symbol:path}/expiries", tags=["options"])
def option_expiries(symbol: str, db: Session = Depends(get_db)):
    return options.expiries(db, resolve(db, symbol), data_sync.now_ist().date())


def _indication(db: Session, key: str, mode: str, view: dict, expiry: str, iv: dict, now: datetime) -> dict:
    """What the scanner says for this instrument and mode, turned into an option decision: call or put side,
    whether it is time to enter, the plan's levels as estimated premiums, and the confirmation score."""
    saved = db.get(ModeResult, (key, mode))
    r = dict(saved.data) if saved and saved.data else results.build(db, key, mode)
    sig, z = r["signal"], r.get("ltf_zone")
    out = {"mode": mode, "signal": sig["signal"], "reason": sig.get("reason"), "side": None, "curve": r.get("curve"), "itf_trend": r.get("itf_trend"),
           "zone": z, "scanner_score": sig.get("score"), "zone_type": sig.get("zone_type"), "status": None, "status_note": None,
           "entry_type": None, "entry_waiting": False,
           "levels": None, "confirmation": r.get("confirmation")}
    if sig["signal"] == "NO_TRADE" or not z:
        return out
    buy = sig["signal"] == "BUY"
    out["side"] = "call" if buy else "put"
    kind = sig.get("primary_entry") or "TYPE_1"
    plan_ = sig.get({"TYPE_1": "type1", "TYPE_2": "type2", "TYPE_3": "type3"}[kind]) or {}
    stop = plan_.get("stoploss")
    entry = plan_.get("entry") if plan_.get("entry") is not None else z["proximal"]     # types 2 and 3 have no price until they happen
    target = plan_.get("target")
    if target is None and stop is not None:
        target = entry + (1 if buy else -1) * float(settings_store.get(db, "target_rr")) * abs(entry - stop)
    out["entry_type"], out["entry_waiting"] = kind, bool(sig.get("waiting"))
    spot = view.get("spot") or live.state["prices"].get(key) or r.get("cmp")
    if spot and entry and stop:
        away = 100 * ((spot - entry) if buy else (entry - spot)) / entry
        reach = float(settings_store.get(db, "approach_pct"))
        beyond = spot < stop if buy else spot > stop
        out["status"], out["status_note"] = (("invalid", "price is beyond the stop loss") if beyond else
                                             ("enter", "price is at the entry zone") if away <= 0 and kind == "TYPE_1" else
                                             ("enter", f"entry type {kind[-1]} has happened") if away <= 0 and not sig.get("waiting") else
                                             ("get ready", f"price is at the zone: entry type {kind[-1]} waits for the candles to confirm") if away <= 0 else
                                             ("get ready", f"{away:.2f}% from the entry zone") if away <= reach else
                                             ("wait", f"{away:.1f}% from the entry zone"))
    leg = view.get("suggested_leg")
    if leg and spot and entry and stop and target:
        at = {k: confirm.premium_at(leg, spot, v) for k, v in (("entry", entry), ("stop", stop), ("target", target))}
        lot = db.scalar(select(Instrument.lot_size).where(Instrument.instrument_key == leg["instrument_key"])) or 1
        if None not in at.values():
            risk, reward = at["entry"] - at["stop"], at["target"] - at["entry"]
            budget = float(settings_store.get(db, "paper_capital")) * float(settings_store.get(db, "paper_risk_pct")) / 100
            out["levels"] = {"entry": entry, "stop": stop, "target": target, "premium_entry": at["entry"], "premium_stop": at["stop"],
                             "premium_target": at["target"], "lot_size": lot, "risk_per_lot": round(risk * lot, 2), "reward_per_lot": round(reward * lot, 2),
                             "rr": round(reward / risk, 2) if risk > 0 else None, "lots_for_risk": int(budget // (risk * lot)) if risk > 0 else None,
                             "risk_budget": round(budget)}
    days_left = (date.fromisoformat(expiry) - now.date()).days if expiry else None
    extra = confirm.option_checks(sig["signal"], leg, out["levels"], view, iv, days_left, entry, target)
    out["confirmation"] = confirm.summary(((r.get("confirmation") or {}).get("checks") or []) + extra)
    return out


@app.get("/api/options/{symbol:path}", tags=["options"])
async def option_chain(symbol: str, expiry: str | None = None, zone_id: int | None = None, mode: str = "MONTHLY",
                       db: Session = Depends(get_db)):
    """Live option chain near the money, with put-call ratio, open interest change and build-up since the previous close,
    liquidity flags, IV percentile from saved snapshots, the open-interest walls and a suggested strike. `indication`
    carries the scanner's side for the chosen mode, the entry status, premium estimates and the confirmation score."""
    key = resolve(db, symbol)
    now = data_sync.now_ist()
    mode = mode.upper() if mode.upper() in config.MODES else "MONTHLY"
    if not expiry:
        exp = options.expiries(db, key, now.date())
        if not exp:
            raise HTTPException(404, "No option contracts found for this instrument. Refresh instruments, or it has no options.")
        expiry = exp[0]
    zone = db.get(Zone, zone_id) if zone_id else None
    if zone is None:          # no zone named: use the entry zone of the scanner's result for this mode
        saved = db.get(ModeResult, (key, mode))
        z = (saved.data or {}).get("ltf_zone") if saved else None
        if z and (saved.data or {}).get("signal", {}).get("signal") != "NO_TRADE":
            zone = SimpleNamespace(id=z["zone_id"], side=z["side"], proximal=z["proximal"], distal=z["distal"], timeframe=z["timeframe"])
    view = options.build_view(db, await client.option_chain(key, expiry), zone)
    iv = options.iv_percentile(db, key, now)
    return {"instrument_key": key, "expiry": expiry, "as_of": now, **view, "iv": iv,
            "indication": _indication(db, key, mode, view, expiry, iv, now),
            "zone": {"id": zone.id, "side": zone.side, "proximal": zone.proximal, "distal": zone.distal, "timeframe": zone.timeframe} if zone else None}


# ---------------------------------------------------------------- results (2)
def _result_row(db: Session, key: str, mode: str, names: dict, fresh: bool = False, saved: ModeResult | None = None) -> dict:
    """One result for a page. Read from the result saved at the last scan; worked out (and saved) here only for one
    instrument at a time (the chart), never for the whole dashboard."""
    saved = saved if saved is not None else db.get(ModeResult, (key, mode))
    if saved and saved.data and not fresh:
        data = dict(saved.data)
    else:
        data = results.build(db, key, mode)
        results.save(db, key, mode, data)
        db.commit()
        saved = db.get(ModeResult, (key, mode))
    price = live.state["prices"].get(key)
    return {**data, "symbol": names.get(key) or key.split("|")[-1], "is_index": "_INDEX|" in key, "live_price": price,
            "updated_at": saved.updated_at if saved else None, "signal_since": saved.signal_since if saved else None}


_BUILDING: set[tuple[str, str]] = set()      # (instrument, mode) results being built in the background now


async def _build_missing(pairs: list[tuple[str, str]]) -> None:
    """Results the dashboard asked for that were never saved (a mode switched off in Settings, or an older version):
    built in the scan workers, one after another, and saved. The dashboard shows them as soon as they are there."""
    try:
        for key, mode in pairs:
            try:
                await scanpool.call(key, scanner.build_result, key, mode)
            except Exception:
                log.exception("could not build the %s result of %s", mode, key)
            finally:
                _BUILDING.discard((key, mode))
    finally:
        for p in pairs:
            _BUILDING.discard(p)


def _results_board(mode: str) -> tuple[dict, list[str]]:
    """The dashboard, read in one go: the saved results of every ready instrument in one query. Nothing is worked out
    here. Returns the board and the ready instruments that have no saved result for this mode yet."""
    with SessionLocal() as db:
        keys = universe(db)
        names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all()) if keys else {}
        state = status.overview(db, keys)
        ready = [k for k in keys if state[k]["ready"]]
        saved = {r.instrument_key: r for r in db.scalars(select(ModeResult).where(ModeResult.mode == mode, ModeResult.instrument_key.in_(ready)))} if ready else {}
        have = [k for k in ready if saved.get(k) is not None and saved[k].data]
        missing = [k for k in ready if k not in set(have)]
        board = {"mode": mode, "frames": list(config.MODES[mode]), "total": len(keys), "ready": len(have),
                 "direction_rule": settings_store.get(db, "direction_rule") or "location",
                 "approach_pct": settings_store.get(db, "approach_pct"),
                 "pending": [{"instrument_key": k, "symbol": names.get(k) or k.split("|")[-1], **state[k]} for k in keys if not state[k]["ready"]]
                 + [{"instrument_key": k, "symbol": names.get(k) or k.split("|")[-1], **state[k], "state": "scanning",
                     "detail": "the result of this mode is being worked out"} for k in missing],
                 "busy": [names.get(k) or k.split("|")[-1] for k in have if state[k]["state"] in ("downloading", "scanning")],
                 "rows": [_result_row(db, k, mode, names, saved=saved[k]) for k in have]}
        return board, missing


@app.get("/api/results", tags=["scan"])
async def results_list(mode: str = "MONTHLY"):
    """The dashboard: the saved GTF result of every ready instrument for the chosen mode, plus the instruments still on
    their way. Only reads: an instrument whose result for this mode was never saved is listed as on its way and its
    result is worked out in the background, so the page never waits for a scan."""
    mode = mode.upper()
    if mode not in config.MODES:
        raise HTTPException(400, f"mode must be one of {list(config.MODES)}")
    board, missing = await asyncio.to_thread(_results_board, mode)
    new = [(k, mode) for k in missing if (k, mode) not in _BUILDING]
    if new:
        _BUILDING.update(new)
        asyncio.get_running_loop().create_task(_build_missing(new))
    return board


@app.get("/api/result/{symbol:path}", tags=["scan"])
def result_one(symbol: str, mode: str = "MONTHLY", db: Session = Depends(get_db)):
    """One instrument in one mode, for the chart."""
    mode = mode.upper()
    if mode not in config.MODES:
        raise HTTPException(400, f"mode must be one of {list(config.MODES)}")
    key = resolve(db, symbol)
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key == key)).all())
    return _result_row(db, key, mode, names)


# ---------------------------------------------------------------- scan-date check (1)
@app.post("/api/scancheck", tags=["backtest"])
async def scan_check(symbols: list[str] | str = Body("all"), mode: str = Body("MONTHLY"), scan_date: date = Body(...),
                     cost_pct: float = Body(0.05), save: bool = Body(False), db: Session = Depends(get_db)):
    """What the rules said about each stock on one date, from the candles up to that date only, and what then
    happened to the entry its trade score takes (type 1, or types 2 and 3) in the candles after it.
    save=true keeps the report so it can be reopened later from the list of past checks."""
    mode = mode.upper()
    if mode not in config.MODES:
        raise HTTPException(400, f"mode must be one of {list(config.MODES)}")
    keys = status.ready_keys(db, universe(db)) if symbols in (None, "all") else [resolve(db, x) for x in symbols]
    if not keys:
        raise HTTPException(400, "No ready stock to check. Download and scan some first.")
    names = dict(db.execute(select(Instrument.instrument_key, Instrument.symbol).where(Instrument.instrument_key.in_(keys))).all())

    trail = trailing.options({k: settings_store.get(db, k) for k in trailing.OPTION_KEYS})    # the trailing stop of the Settings page

    # each stock in a worker process on MySQL (several at once), else one after another in a thread: the pages keep answering
    found = await scanpool.map_heavy(scancheck.check_key, [(k, mode, scan_date, cost_pct, trail) for k in keys])
    rows = [{**r, "symbol": names.get(k) or k.split("|")[-1]} for k, r in zip(keys, found)]
    out = {"id": None, "mode": mode, "scan_date": str(scan_date), "rows": rows, "summary": scancheck.summarize(rows), "trail": trail}
    if save:
        run = BacktestRun(status="done", created_at=data_sync.now_ist(), ended_at=data_sync.now_ist(), progress=f"{len(rows)} stocks",
                          settings={"kind": "scan", "mode": mode, "scan_date": str(scan_date), "symbols": keys, "cost_pct": cost_pct, "trail": trail},
                          summary={"summary": out["summary"], "rows": rows})
        db.add(run)
        db.commit()
        out["id"] = run.id
    return out


def _is_scan(r: BacktestRun) -> bool:
    return isinstance(r.settings, dict) and r.settings.get("kind") == "scan"


@app.get("/api/scanchecks", tags=["backtest"])
def scan_checks(limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    """Past scan-date checks, newest first, with their totals per plan."""
    runs = [r for r in db.scalars(select(BacktestRun).order_by(BacktestRun.id.desc()).limit(limit * 3)).all() if _is_scan(r)][:limit]
    return [{"id": r.id, "created_at": r.created_at, "mode": r.settings["mode"], "scan_date": r.settings["scan_date"],
             "stocks": len(r.settings.get("symbols") or []), "summary": (r.summary or {}).get("summary")} for r in runs]


@app.get("/api/scancheck/{check_id}", tags=["backtest"])
def scan_check_get(check_id: int, db: Session = Depends(get_db)):
    """One saved scan-date check, exactly as it was reported."""
    r = db.get(BacktestRun, check_id)
    if not r or not _is_scan(r):
        raise HTTPException(404, "No such saved check")
    return {"id": r.id, "created_at": r.created_at, "mode": r.settings["mode"], "scan_date": r.settings["scan_date"],
            "cost_pct": r.settings.get("cost_pct"), "trail": r.settings.get("trail"),
            "rows": (r.summary or {}).get("rows", []), "summary": (r.summary or {}).get("summary", {})}


@app.delete("/api/scancheck/{check_id}", tags=["backtest"])
def scan_check_delete(check_id: int, db: Session = Depends(get_db)):
    r = db.get(BacktestRun, check_id)
    if not r or not _is_scan(r):
        raise HTTPException(404, "No such saved check")
    db.delete(r)
    db.commit()
    return {"deleted": check_id}