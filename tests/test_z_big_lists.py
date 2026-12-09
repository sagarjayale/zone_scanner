"""Big stock lists: Nifty 100/200/500, Midcap 150, Smallcap 250 and the F&O stocks from the Upstox file; adding many
stocks (downloaded after the close when added in market hours, F&O first), the progress line, smart sync and the
Saturday list update."""
import asyncio
from datetime import datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import live, settings_store, status
from app.data import indices
from app.db import SessionLocal
from app.jobs import scheduler as jobs
from app.main import app
from app.models import Instrument, InstrumentStatus, Setting

STOCKS = [("BIGA", "INE0BIG00011"), ("BIGB", "INE0BIG00029"), ("BIGC", "INE0BIG00037"), ("BIGD", "INE0BIG00045")]
KEYS = [f"NSE_EQ|{i}" for _, i in STOCKS]


def seed(db):
    for sym, isin in STOCKS:
        db.merge(Instrument(instrument_key=f"NSE_EQ|{isin}", symbol=sym, name=sym.title(), segment="NSE_EQ", instrument_type="EQ"))
    # options on BIGB and BIGD only (a CE and a PE each), plus a future on BIGA, which does not make it an F&O option stock
    for sym, isin in (("BIGB", "INE0BIG00029"), ("BIGD", "INE0BIG00045")):
        for t in ("CE", "PE"):
            db.merge(Instrument(instrument_key=f"NSE_FO|BIG{sym}{t}", symbol=f"{sym} 30 DEC 100 {t}", segment="NSE_FO", instrument_type=t,
                                underlying_key=f"NSE_EQ|{isin}", strike=100.0, lot_size=500))
    db.merge(Instrument(instrument_key="NSE_FO|BIGAFUT", symbol="BIGA FUT", segment="NSE_FO", instrument_type="FUT", underlying_key=KEYS[0]))
    db.commit()


def clean(db, universe):
    db.execute(delete(Instrument).where(Instrument.instrument_key.like("NSE_%|%BIG%")))
    db.execute(delete(InstrumentStatus).where(InstrumentStatus.instrument_key.in_(KEYS)))
    db.execute(delete(Setting).where(Setting.key.in_(("index_watch", "index_left", "smart_sync_above", "index_members:nifty500"))))
    db.commit()
    settings_store.put(db, "universe", universe)


def test_fno_list_comes_from_the_upstox_file_and_fno_first():
    with SessionLocal() as db:
        before = list(settings_store.get(db, "universe") or [])
        seed(db)
        try:
            rows = indices.fno_rows(db)
            mine = [r["symbol"] for r in rows if r["symbol"].startswith("BIG")]
            assert mine == ["BIGB", "BIGD"]                                        # a future alone does not count
            assert jobs.fno_first(db, KEYS) == [KEYS[1], KEYS[3], KEYS[0], KEYS[2]]
            assert set(indices.LABELS) >= {"nifty100", "nifty200", "nifty500", "niftymidcap150", "niftysmallcap250", "fno"}
            assert indices.INDICES["nifty500"] == ("Nifty 500", "ind_nifty500list.csv")
        finally:
            clean(db, before)


def test_index_route_for_fno_and_nifty500(monkeypatch):
    async def fake_fetch(name):
        return "Company Name,Industry,Symbol,Series,ISIN Code\nBig A,Metals,BIGA,EQ,INE0BIG00011\nBig C,IT,BIGC,EQ,INE0BIG00037\n", "https://x/ind_nifty500list.csv"
    monkeypatch.setattr(indices, "fetch_csv", fake_fetch)
    with SessionLocal() as db:
        before = list(settings_store.get(db, "universe") or [])
        seed(db)
        settings_store.put(db, "index_watch", ["nifty500"])
    try:
        with TestClient(app) as c:
            f = c.get("/api/instruments/index/fno").json()
            assert f["index"] == "F&O stocks (from Upstox)" and f["source"] is None and {"BIGB", "BIGD"} <= {r["symbol"] for r in f["rows"]}
            n = c.get("/api/instruments/index/nifty500").json()
            assert n["index"] == "Nifty 500" and n["count"] == 2 and n["watched"] is True
            assert c.post("/api/instruments/match", json={"text": " ".join(f"S{i}" for i in range(550))}).status_code == 200
            assert c.post("/api/instruments/match", json={"text": " ".join(f"S{i}" for i in range(601))}).status_code == 400
            assert c.put("/api/settings", json={"index_watch": ["nifty500", "nope"]}).status_code == 400
            assert c.put("/api/settings", json={"smart_sync_above": -1}).status_code == 400
            ok = c.put("/api/settings", json={"index_watch": ["fno", "nifty500", "fno"], "smart_sync_above": 100}).json()
            assert ok["index_watch"] == ["fno", "nifty500"] and ok["smart_sync_above"] == 100
            assert not any(k.startswith("index_members:") for k in ok)
    finally:
        with SessionLocal() as db:
            clean(db, before)


def test_big_add_in_market_hours_waits_for_the_close_and_progress(monkeypatch):
    started = []
    monkeypatch.setattr("app.main.start_job", lambda name, work: started.append(name) or 4242)
    monkeypatch.setattr("app.main.jobs.BIG_ADD", 2)
    with SessionLocal() as db:
        before = list(settings_store.get(db, "universe") or [])
        seed(db)
    try:
        with TestClient(app) as c:
            monkeypatch.setattr("app.main.live.market_open", lambda now: True)
            r = c.put("/api/settings", json={"universe": before + KEYS}).json()
            assert r["download_deferred"] is True and r["sync_job_id"] is None and started == []
            assert r["status"][KEYS[0]]["state"] == "queued" and "15:50" in r["status"][KEYS[0]]["detail"]
            p = c.get("/api/instruments/progress").json()
            assert p["waiting"] >= 4 and p["states"]["queued"] >= 4 and p["deferred"] is True
            assert p["minutes_left"] == round(p["waiting"] * 25 / 950 * 30)
            c.put("/api/settings", json={"universe": before})
            with SessionLocal() as db:
                db.execute(delete(InstrumentStatus).where(InstrumentStatus.instrument_key.in_(KEYS))); db.commit()
            monkeypatch.setattr("app.main.live.market_open", lambda now: False)
            r = c.put("/api/settings", json={"universe": before + KEYS}).json()       # market closed: starts now
            assert r["download_deferred"] is False and r["sync_job_id"] == 4242 and started == ["new instruments"]
    finally:
        with SessionLocal() as db:
            clean(db, before)


def test_smart_sync_picks_active_stocks(monkeypatch):
    z = lambda key: SimpleNamespace(instrument_key=key)
    p = lambda entry, stop: SimpleNamespace(entry=entry, stop=stop)
    monkeypatch.setattr(live, "watch_rows", lambda db: [(z(KEYS[0]), p(100, 90)), (z(KEYS[1]), p(100, 90)), (z(KEYS[2]), p(100, 90))])
    monkeypatch.setattr(live, "state", {**live.state, "prices": {KEYS[0]: 108.0, KEYS[1]: 125.0}})   # A within 1 R, B 2.5 R away, C no price
    monkeypatch.setattr(jobs.paper, "live_orders", lambda db: [SimpleNamespace(instrument_key=KEYS[3])])
    monkeypatch.setattr(jobs.paper, "open_trades", lambda db: [])
    with SessionLocal() as db:
        keys = ["NSE_INDEX|Nifty 50"] + KEYS + ["NSE_EQ|INE0BIG00099"]
        assert jobs.active_keys(db, keys, datetime(2026, 12, 7, 10, 0)) == ["NSE_INDEX|Nifty 50", KEYS[0], KEYS[2], KEYS[3]]
        settings_store.put(db, "smart_sync_above", 3)
        try:
            assert jobs.smart_sync_on(db, keys) is True and jobs.smart_sync_on(db, keys[:3]) is False
            settings_store.put(db, "smart_sync_above", 0)
            assert jobs.smart_sync_on(db, keys) is False                            # 0 = off
        finally:
            db.execute(delete(Setting).where(Setting.key == "smart_sync_above")); db.commit()


def test_saturday_update_adds_new_members_and_only_marks_those_that_left(monkeypatch):
    calls = []

    async def members(db, name):
        return [{"symbol": "BIGA", "isin": "INE0BIG00011"}, {"symbol": "BIGC", "isin": "INE0BIG00037"}], None
    monkeypatch.setattr(indices, "members", members)

    async def no_download(client, now=None):
        calls.append("download")
    monkeypatch.setattr(jobs, "queued_downloads", no_download)
    with SessionLocal() as db:
        before = list(settings_store.get(db, "universe") or [])
        seed(db)
        settings_store.put(db, "universe", before + [KEYS[0], KEYS[1]])
        settings_store.put(db, "index_members:nifty500", [KEYS[0], KEYS[1]])     # last week: A and B
        settings_store.put(db, "index_watch", ["nifty500"])
    try:
        asyncio.run(jobs.index_update(None))
        with SessionLocal() as db:
            uni = settings_store.get(db, "universe")
            assert KEYS[2] in uni and KEYS[1] in uni                              # C added; B kept although it left
            assert settings_store.get(db, "index_left") == {KEYS[1]: "Nifty 500"}
            assert settings_store.get(db, "index_members:nifty500") == [KEYS[0], KEYS[2]]
            assert status.overview(db, [KEYS[2]])[KEYS[2]]["state"] == "queued"
        assert calls == ["download"]
        with SessionLocal() as db:
            settings_store.put(db, "index_watch", [])
        assert asyncio.run(jobs.index_update(None)) is None                       # nothing watched: nothing done
    finally:
        with SessionLocal() as db:
            clean(db, before)


def test_pages_offer_the_new_lists_and_progress():
    with TestClient(app) as c:
        s = c.get("/settings").text
        for v in ("nifty100", "nifty200", "nifty500", "niftymidcap150", "niftysmallcap250", "fno"):
            assert f'value="{v}"' in s
        assert 'id="idx-watch"' in s and 'id="left-index"' in s
        assert 'id="progress-line"' in c.get("/data").text
        js = c.get("/static/js/data.js").text
        assert "/api/instruments/progress" in js and "30000" in js
        assert "index_watch" in c.get("/static/js/settings.js").text
