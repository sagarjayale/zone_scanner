"""GTF EYE / Premium: separate In zone and Reacting criteria, the zone freshness filter and the badges."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.engine import eye
from app.main import app

T0 = datetime(2026, 11, 1)


def zone(prox=575.9, dist=571.0, touches=0, side="demand"):
    return SimpleNamespace(id=1, side=side, proximal=prox, distal=dist, pattern="DBR", score=5.5, label="TYPE_2_3", status="fresh" if not touches else "tested",
                           touches=touches, in_visit=False, created_ts=T0)


def bar(day, low, high=590.0, close=580.0):
    return (high, low, close, T0 + timedelta(days=day))


AWAY = [bar(5, 579), bar(6, 580), bar(7, 581)]          # no recent candle touched 575.9


def view(z, price, candles, limit):
    return eye.side_view([z], "demand", price, candles, 1.0, before_limit=limit)


def test_in_zone_fresh_first_touch_and_tested():
    v = view(zone(), 574, AWAY, 0)
    assert (v["state"], v["badge"], v["tests_before"]) == ("in_zone", "fresh", 0)          # never touched: the GTF zone
    touching = [bar(5, 579), bar(6, 580), bar(7, 574)]                                       # the last closed candle reached it
    v = view(zone(touches=1), 574, touching, 0)
    assert (v["state"], v["badge"], v["tests_before"]) == ("in_zone", "first", 0)          # fresh until this visit
    assert view(zone(touches=1), 574, AWAY, 0) is None                                      # touched long ago: not fresh
    v = view(zone(touches=1), 574, AWAY, 1)
    assert (v["badge"], v["tests_before"]) == ("tested", 1)


def test_reacting_with_when_it_was_touched():
    touched = [bar(5, 579), bar(6, 572.5), bar(7, 577)]                                      # touched 2 candles ago
    v = view(zone(touches=1), 576.95, touched, 0)
    assert (v["state"], v["badge"], v["touched_ago"], v["reaction_r"]) == ("reacting", "first", 2, 0.21)
    assert view(zone(touches=2), 576.95, touched, 0) is None                        # tested once before: not under fresh only
    v = view(zone(touches=2), 576.95, touched, 1)
    assert (v["state"], v["badge"], v["tests_before"]) == ("reacting", "tested", 1)
    assert view(zone(touches=1), 590, touched, 0) is None                           # more than 2 zone heights: the bounce is done


def test_approaching_and_all_zones():
    v = view(zone(), 580, AWAY, 0)
    assert (v["state"], v["badge"]) == ("approaching", "fresh")
    assert view(zone(touches=1), 580, AWAY, 0) is None
    assert view(zone(touches=5), 580, AWAY, 1) is None
    assert view(zone(touches=5), 580, AWAY, None)["badge"] == "tested"                       # all active zones


def test_the_old_rule_is_kept_without_the_filter():
    z = zone(touches=3)
    assert eye.side_view([z], "demand", 574, [], 1.0, max_tests=1) is None
    assert eye.side_view([z], "demand", 574, [], 1.0)["state"] == "in_zone" and "badge" not in eye.side_view([z], "demand", 574, [], 1.0)


def test_api_and_pages():
    with TestClient(app) as c:
        assert c.get("/api/eye?mode=DAILY&freshness=new").status_code == 400
        assert c.get("/api/eye?mode=DAILY").json()["freshness"] == "fresh"
        assert c.get("/api/eye?mode=DAILY&freshness=all").json()["freshness"] == "all"
        e = c.get("/eye").text
        assert 'data-v="in_zone"' in e and 'data-v="reacting"' in e and 'id="f-fresh"' in e
        assert 'id="f-fresh"' in c.get("/premium").text
        js = c.get("/static/js/eyecommon.js").text
        assert "freshness=${loadFreshness()}" in js and "FIRST TOUCH" in js and "touched_ago" in js
        assert "prefs.crit.includes(z.state)" in c.get("/static/js/eye.js").text
        assert ".eye-badge.tested" in c.get("/static/css/app.css").text
