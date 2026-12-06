"""Location jitter: every upload reports a slightly different point."""

from __future__ import annotations

import math
import random

from app.services.geo import LOCATION_JITTER_M, jitter_latlng, jitter_location


def _distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def test_jitter_stays_within_radius():
    rng = random.Random(1234)
    lat, lng = 30.123456, 120.654321  # 杭州附近
    for _ in range(500):
        jlat, jlng = jitter_latlng(lat, lng, rng=rng)
        # 80 m budget plus sub-metre rounding of the 6-decimal output
        assert _distance_m(lat, lng, jlat, jlng) <= LOCATION_JITTER_M + 0.5


def test_jitter_varies_between_uploads():
    rng = random.Random(0)
    seen = {jitter_latlng(30.0, 120.0, rng=rng) for _ in range(10)}
    assert len(seen) == 10


def test_jitter_covers_directions():
    rng = random.Random(42)
    lat, lng = 30.0, 120.0
    north = east = south = west = 0
    for _ in range(400):
        jlat, jlng = jitter_latlng(lat, lng, rng=rng)
        north += jlat > lat
        south += jlat < lat
        east += jlng > lng
        west += jlng < lng
    assert min(north, south, east, west) > 50  # no axis bias


def test_jitter_location_keeps_other_fields_and_input():
    rng = random.Random(7)
    location = {
        "address": "某地",
        "latitude": 30.1,
        "longitude": 120.2,
        "city": "杭州市",
        "distance": 12.0,
    }
    out = jitter_location(location, rng=rng)
    assert out["address"] == "某地"
    assert out["city"] == "杭州市"
    assert out["distance"] == 12.0
    assert location["latitude"] == 30.1 and location["longitude"] == 120.2  # input untouched
    assert _distance_m(30.1, 120.2, out["latitude"], out["longitude"]) <= LOCATION_JITTER_M + 0.5


def test_jitter_location_preserves_string_coordinates():
    out = jitter_location({"latitude": "30.1", "longitude": "120.2"}, rng=random.Random(3))
    assert isinstance(out["latitude"], str) and isinstance(out["longitude"], str)
    assert _distance_m(30.1, 120.2, float(out["latitude"]), float(out["longitude"])) <= LOCATION_JITTER_M + 0.5


def test_jitter_location_without_usable_coordinates_is_unchanged():
    assert jitter_location({}) == {}
    assert jitter_location(None) == {}
    assert jitter_location({"address": "x"}) == {"address": "x"}
    broken = {"latitude": None, "longitude": 120.0}
    assert jitter_location(broken) == broken
