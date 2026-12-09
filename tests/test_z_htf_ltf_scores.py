"""HTF and LTF scores: the helpers, automatic paper and option orders with an HTF floor, the EYE's LTF score,
the option paper chart popup route, the page filters and the settings ranges."""
import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import live, settings_store
from app.db import SessionLocal
from app.main import app
from app.models import TradePlan
from app.sim import optionpaper, paper
from tests.test_z_auto_closed import _clear as _clear_paper, _unset
from tests.test_z_option_paper import NOW, FakeClient, _clear as _clear_opt, setup
from tests.test_z_other_ltf_zones import build, seed


def test_plan_scores_reads_the_ltf_and_htf_scores():
    z = SimpleNamespace(side="demand", score=6.0)
    assert live.plan_scores(z, SimpleNamespace(context={"score": 7.5, "demand": {"score": 8.0}, "supply": {"score": 3.0}})) == (8.0, 7.5)
    assert live.plan_scores(SimpleNamespace(side="supply", score=6.0), SimpleNamespace(context={"demand": {"score": 8.0}, "supply": {"score": 3.0}})) == (3.0, 6.0)
    assert live.plan_scores(z, SimpleNamespace(context={"htf_score": 9, "demand": {"score": 2}})) == (9.0, 6.0)
    assert live.plan_scores(z, None) == (None, 6.0)                          # no plan: the zone's own score is the LTF score


def test_score_floor_says_which_score_is_low():
    assert live.score_floor_why(8, 8, 7, 8) is None
    assert live.score_floor_why(8, 7, 0, 8) == "LTF score 7 is below your auto LTF score 8"
    assert live.score_floor_why(5, 8, 6, 8) == "HTF score 5 is below your auto HTF score 6"
    assert live.score_floor_why(None, 8, 6, 8) == "no HTF zone score"
    assert live.score_floor_why(None, 8, 0, 8) is None                       # HTF floor off: a missing HTF score is fine


def test_paper_auto_uses_the_htf_floor():
    key, now = "NSE_EQ|HL1", NOW
    with SessionLocal() as db:
        seed(db, key)
        build(db, key)
        rows = [(z, p) for z, p in live.watch_rows(db) if z.instrument_key == key]
        htf, ltf = live.plan_scores(*rows[0])
        assert htf is not None
        settings_store.put(db, "paper_auto_min_score", ltf)
        settings_store.put(db, "paper_auto_min_htf", min(10, htf + 1))
        try:
            out = paper.auto_run(db, rows, now)
            assert out["placed"] == [] and out["skipped"][0]["why"] == f"HTF score {htf:g} is below your auto HTF score {min(10, htf + 1):g}"
            assert paper.summary(db, {})["auto_min_htf"] == min(10, htf + 1)
            settings_store.put(db, "paper_auto_min_htf", htf)
            assert len(paper.auto_run(db, rows, now)["placed"]) == 1
        finally:
            _unset(db, "paper_auto_min_score", "paper_auto_min_htf")
        _clear_paper(db, key)


def test_option_auto_uses_the_htf_floor_and_saves_the_htf_score(monkeypatch):
    key, under = "NSE_EQ|HL2", "OHL"
    plan_id = setup(key, under)
    real = live.watch_rows
    monkeypatch.setattr(live, "watch_rows", lambda db: [(z, p) for z, p in real(db) if z.instrument_key == key])
    with SessionLocal() as db:
        rows = live.watch_rows(db)
        htf, ltf = live.plan_scores(*rows[0])
        settings_store.put(db, "opt_auto_min_score", ltf)
        settings_store.put(db, "opt_auto_min_htf", min(10, htf + 1))
        try:
            optionpaper._tried.clear()
            out = asyncio.run(optionpaper.auto_place(db, FakeClient(530.0, under), rows, NOW, force=True))
            assert out["placed"] == [] and out["skipped"][0]["why"].startswith(f"HTF score {htf:g} is below")
            settings_store.put(db, "opt_auto_min_htf", htf)
            optionpaper._tried.clear()
            out = asyncio.run(optionpaper.auto_place(db, FakeClient(530.0, under), rows, NOW, force=True))
            assert len(out["placed"]) == 1
        finally:
            _unset(db, "opt_auto_min_score", "opt_auto_min_htf")
    monkeypatch.setattr("app.main.data_sync.now_ist", lambda: NOW)
    with TestClient(app) as c:
        pos = c.get("/api/option-paper/positions").json()
        o = pos["pending"][0]
        assert o["htf_score"] == htf and o["score"] == ltf and o["plan_id"] == plan_id
        d = c.get(f"/api/option-paper/{o['id']}/detail").json()
        assert d["trade"]["id"] == o["id"] and d["trade"]["htf_score"] == htf
        assert d["zone"]["proximal"] is not None and d["zone"]["timeframe"]
        assert c.get("/api/option-paper/99999999/detail").status_code == 404
        sig = [s for s in pos["signals"] if s["instrument_key"] == key]
        assert all("htf_score" in s for s in sig)
    with SessionLocal() as db:
        _clear_opt(db, key)


def test_settings_ranges_for_the_htf_floors():
    with TestClient(app) as c:
        try:
            assert c.put("/api/settings", json={"paper_auto_min_htf": 11}).status_code == 400
            assert c.put("/api/settings", json={"opt_auto_min_htf": -1}).status_code == 400
            assert c.put("/api/settings", json={"paper_auto_min_htf": 6, "opt_auto_min_htf": 7}).status_code == 200
            assert c.get("/api/option-paper/positions").json()["settings"]["opt_auto_min_htf"] == 7
        finally:
            with SessionLocal() as db:
                _unset(db, "paper_auto_min_htf", "opt_auto_min_htf")


def test_pages_have_the_score_filters_and_the_chart_popup():
    with TestClient(app) as c:
        eye = c.get("/eye").text
        assert 'id="f-ltf"' in eye and "HTF score" in eye
        assert 'id="f-scores"' in c.get("/premium").text
        p = c.get("/paper").text
        assert 'id="auto-htf"' in p and 'id="p-scores-open"' in p and 'class="paper-view chart-popup"' in p and 'aria-modal="true"' in p
        o = c.get("/option-paper").text
        assert 'id="opt_auto_min_htf"' in o and 'id="o-scores-closed"' in o and 'id="view-chart"' in o and "tradechart.js" in o
        common = c.get("/static/js/common.js").text
        assert "const ChartPopup" in common and "function passesHtfLtf" in common and 'e.key === "Escape"' in common
        js = c.get("/static/js/optionpaper.js").text
        assert "/api/option-paper/${id}/detail" in js and "TradeChart.show" in js and "opt_auto_min_htf" in js and "keepIn" in js
        pj = c.get("/static/js/paper.js").text
        assert "paper_auto_min_htf" in pj and "ChartPopup.opened" in pj and "keepIn" in pj
        assert ".chart-popup.open" in c.get("/static/css/app.css").text
