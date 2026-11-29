"""hamtools resources: the curated store, bundled NOAA Weather Radio data, topic output, web API, rule."""
import asyncio

import pytest

from app import geo
from app import hamtools as H
from app import resources as R
from app import tools as T
from app.brain import tool_rules

from .test_web import auth, with_client

HOME = (39.80, -89.64)  # a made-up "Springfield" for the fake geocoder
PLACES = {"springfield": (*HOME, "Springfield, Illinois"), "62701": (*HOME, "Springfield, Illinois"),
          "far town": (45.0, -100.0, "Far Town, South Dakota"), "nearby": (39.95, -89.64, "Nearby, Illinois")}
NWR = """call,freq_mhz,site,state,lat,lon,status
WXJ76,162.400,Close But Off,IL,39.80000,-89.64000,out of service
KZZ01,162.550,Springfield,IL,39.85000,-89.60000,normal
KZZ02,162.475,Lincoln,IL,40.20000,-89.60000,degraded
KZZ03,162.425,Peoria,IL,40.70000,-89.60000,normal
KZZ04,162.500,Far Away,SD,45.00000,-100.00000,normal
"""


def run(coro):
    return asyncio.run(coro)


async def fake_locate(client, place):
    hit = PLACES.get(" ".join(str(place).lower().split()))
    if not hit:
        raise T.ToolError(f"couldn't find a place called {place!r}")
    return hit


@pytest.fixture
def nwr_csv(tmp_path):
    p = tmp_path / "nwr.csv"
    p.write_text(NWR)
    yield p
    R._nwr.pop(str(p), None)


@pytest.fixture(autouse=True)
def fake_geo(monkeypatch):
    monkeypatch.setattr(geo, "locate", fake_locate)


def test_store_add_update_delete(tmp_path):
    rl = R.ResourceList(tmp_path / "r.json")
    assert rl.all() == [] and rl.count() == 0
    a = rl.add("ARES", " County\n ARES ", "62701", *HOME, 30, "Net Mon 8pm 146.940- PL 100")
    assert a["id"] == 1 and a["kind"] == "ares" and a["name"] == "County ARES" and a["radius_mi"] == 30.0
    b = rl.add("club", "Radio Club", "62701", *HOME, 10, "Meets 1st Tue")
    assert b["id"] == 2 and [i["kind"] for i in rl.all()] == ["ares", "club"]
    u = rl.update(2, {"text": "Meets 2nd Tue", "radius_mi": "15", "id": 99})
    assert u["text"] == "Meets 2nd Tue" and u["radius_mi"] == 15.0 and u["id"] == 2
    assert len(rl.add("other", "x" * 99, "", 0, 0, 5, "y" * 500)["text"]) == 200
    for bad in ({"kind": "pirate"}, {"radius_mi": 0}, {"radius_mi": "lots"}, {"name": " "}, {"lat": 91}):
        with pytest.raises(ValueError):
            rl.update(1, bad)
    with pytest.raises(KeyError):
        rl.update(42, {"text": "x"})
    rl.delete(3)
    rl.delete(2)
    with pytest.raises(KeyError):
        rl.delete(2)
    assert [i["id"] for i in rl.all()] == [1] and rl.count() == 1


def test_store_near_uses_each_radius(tmp_path):
    rl = R.ResourceList(tmp_path / "r.json")
    rl.add("ares", "Wide", "x", 40.20, -89.64, 40, "a")   # ~27.6 mi from HOME
    rl.add("net", "Narrow", "x", 40.20, -89.64, 20, "b")  # same spot, too small a radius
    rl.add("skywarn", "Here", "x", *HOME, 5, "c")
    got = rl.near(*HOME)
    assert [i["name"] for i in got] == ["Here", "Wide"] and got[0]["distance_mi"] == 0
    assert 27 < got[1]["distance_mi"] < 28.5
    assert rl.near(45.0, -100.0) == []


def test_nwr_near_skips_out_of_service(nwr_csv):
    got = R.nwr_near(*HOME, path=nwr_csv)
    assert [r["call"] for r in got] == ["KZZ01", "KZZ02", "KZZ03"]
    assert got[0]["freq_mhz"] == 162.55 and got[0]["distance_mi"] < got[1]["distance_mi"] < got[2]["distance_mi"]
    assert [r["call"] for r in R.nwr_near(*HOME, n=1, path=nwr_csv)] == ["KZZ01"]


def test_bundled_nwr_csv_is_plausible():
    rows = R.load_nwr()
    assert len(rows) > 500
    assert all(162.4 <= r["freq_mhz"] <= 162.55 for r in rows)
    assert all(-90 <= r["lat"] <= 90 and -180 <= r["lon"] <= 180 and r["call"] and r["site"] for r in rows)
    assert {r["status"] for r in rows} <= {"normal", "degraded", "out of service"}
    assert len(R.nwr_near(*HOME)) == 3


def topic(location, store, nwr_csv):
    return run(H.hamtools(None, "resources", location, {"resources": store, "nwr_path": nwr_csv}))


def test_resources_output_order(tmp_path, nwr_csv):
    rl = R.ResourceList(tmp_path / "r.json")
    rl.add("net", "Evening Net", "x", *HOME, 25, "Daily 9pm 147.000+")
    rl.add("skywarn", "SkyWarn Net", "x", *HOME, 25, "Activated by NWS, 146.940-")
    rl.add("ares", "County ARES", "x", *HOME, 25, "Mon 8pm 146.940- PL 100")
    rl.add("club", "Far Club", "x", 45.0, -100.0, 25, "elsewhere")
    text, meta = topic("Springfield", rl, nwr_csv)
    lines = text.split("\n")
    assert lines[0] == "ARES: County ARES - Mon 8pm 146.940- PL 100."
    assert lines[1] == "SkyWarn: SkyWarn Net - Activated by NWS, 146.940-."
    assert lines[2] == "Nets: Evening Net - Daily 9pm 147.000+."
    assert lines[3] == ("NOAA Weather Radio: KZZ01 162.550 Springfield 4mi; KZZ02 162.475 Lincoln 28mi "
                               "(degraded); KZZ03 162.425 Peoria 62mi.")
    assert "No curated" not in text and "Far Club" not in text and "WXJ76" not in text
    assert meta["curated_kinds"] == ["ares", "skywarn", "net"] and meta["curated"] == 3 and meta["nwr"] == 3
    assert meta["label"] == "Springfield, Illinois"


def test_resources_no_curated_line(tmp_path, nwr_csv):
    rl = R.ResourceList(tmp_path / "r.json")
    text, meta = topic("62701", rl, nwr_csv)
    assert text.split("\n")[:2] == ["No curated local resources near Springfield, Illinois.",
                                    "No curated ARES/SkyWarn info for this area."]
    assert meta["curated_kinds"] == [] and "NOAA Weather Radio: KZZ01" in text
    rl.add("ares", "County ARES", "x", *HOME, 25, "Mon 8pm")
    text, _ = topic("62701", rl, nwr_csv)
    assert "No curated SkyWarn info for this area." in text
    text, meta = topic("far town", rl, nwr_csv)  # nothing curated; nearest NWR is right there
    assert "No curated ARES/SkyWarn info" in text and "KZZ04 162.500 Far Away 0mi" in text and meta["nwr"] == 1


def test_resources_needs_a_location(tmp_path, nwr_csv):
    with pytest.raises(T.ToolError, match="no location"):
        topic("", R.ResourceList(tmp_path / "r.json"), nwr_csv)
    with pytest.raises(T.ToolError, match="couldn't find"):
        topic("Atlantis", R.ResourceList(tmp_path / "r.json"), nwr_csv)


def test_registry_and_rule():
    assert set(H.TOPICS) == set(H.TOPIC_DESC) == set(H.TOPIC_HELP) and "resources" in H.TOPICS
    assert "resources" in T.DEFS["hamtools"]["parameters"]["properties"]["topic"]["enum"]
    assert "NOAA Weather Radio" in T.DEFS["hamtools"]["description"] and "resources 62701" in T.HELP["hamtools"]
    rules = tool_rules({"hamtools": True}, 3)
    assert "topic=resources" in rules and "web_search" in rules and "SkyWarn" in rules


def test_web_api(tmp_path, monkeypatch):
    async def fn(c, bot):
        assert R.STORE is bot.resources
        assert (await c.get("/api/resources")).status == 401
        assert await (await c.get("/api/resources", headers=auth())).json() == []
        new = {"kind": "ares", "name": "County ARES", "place": "62701", "radius_mi": 30, "text": "Mon 8pm"}
        r = await c.post("/api/resources", headers=auth(), json={**new, "place": "Atlantis"})
        assert r.status == 400 and "geocode" in (await r.json())["error"]
        r = await c.post("/api/resources", headers=auth(), json={**new, "kind": "pirate"})
        assert r.status == 400 and "kind" in (await r.json())["error"]
        r = await c.post("/api/resources", headers=auth(), json=new)
        it = await r.json()
        assert r.status == 200 and it["id"] == 1 and (it["lat"], it["lon"]) == HOME
        r = await c.patch("/api/resources/1", headers=auth(), json={"place": "nearby", "text": "Tue 7pm"})
        it = await r.json()
        assert r.status == 200 and it["lat"] == 39.95 and it["text"] == "Tue 7pm" and it["place"] == "nearby"
        assert (await c.patch("/api/resources/1", headers=auth(), json={"place": "Atlantis"})).status == 400
        assert (await c.patch("/api/resources/1", headers=auth(), json={"kind": "x"})).status == 400
        assert (await c.patch("/api/resources/9", headers=auth(), json={"text": "x"})).status == 404
        assert (await (await c.get("/api/status", headers=auth())).json())["resources"] == 1
        assert (await c.delete("/api/resources/1", headers=auth())).status == 200
        assert (await c.delete("/api/resources/1", headers=auth())).status == 404
        assert bot.resources.count() == 0
    with_client(tmp_path, monkeypatch, fn)
