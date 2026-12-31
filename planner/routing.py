"""Plan against the road trace, then validate the actual drive through the pumps."""
import json
import math
import time
from bisect import bisect_left
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPException
from itertools import accumulate, pairwise
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import shapely
from django.conf import settings
from pyproj import Geod, Transformer

from . import fuel
from .errors import CoverageError, PlanError
from .fuel import MILE, RANGE, Offer

CLIENT = "FuelRoute/1.0 (+https://github.com/wackymartinez07-cmd/spotter-fuel-route)"
GEOD = Geod(ellps="WGS84")
CORRIDOR = float(2 * MILE)
MAX_RESPONSE = 12 * 1024 * 1024
calls = ContextVar("routing_calls", default=0)
_starts = deque()
_lock = Lock()


@dataclass(frozen=True, slots=True)
class Route:
    geometry: dict
    legs: tuple[Decimal, ...]
    positions: tuple[Decimal, ...] = ()

    @property
    def distance(self):
        return sum(self.legs)


def _rate_limit(seconds):
    return PlanError("rate_limited", "Routing limit reached. Try again shortly.", 429,
                     retry_after=max(1, math.ceil(seconds)))


def _reserve_start():
    now = time.monotonic()
    while _starts and now - _starts[0] >= 60:
        _starts.popleft()
    if len(_starts) >= 10:
        raise _rate_limit(60 - (now - _starts[0]))
    if _starts and (delay := 1 - (now - _starts[-1])) > 0:
        time.sleep(delay)
    _starts.append(time.monotonic())
    calls.set(calls.get() + 1)


def _request(request):
    with _lock:
        _reserve_start()
        try:
            response = urlopen(request, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            if response.status == 429:
                seconds = response.headers.get("Retry-After", "")
                raise _rate_limit(int(seconds) if seconds.isdecimal() else 60)
            body = response.read(MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE:
                raise ValueError
            data = json.loads(body)
            if data["code"] in ("NoRoute", "NoSegment"):
                raise PlanError("no_route", "No drivable route found. Try different US locations.", 422)
            if response.status != 200 or data["code"] != "Ok":
                raise ValueError
            return data


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _meters(value):
    if not _number(value) or value < 0:
        raise ValueError
    return Decimal(str(value))


def _point(point):
    if not isinstance(point, list) or len(point) != 2 or not all(map(_number, point)):
        raise ValueError
    if not (-180 <= point[0] <= 180 and -90 <= point[1] <= 90):
        raise ValueError


def _parse(data, points, annotations):
    info = data["routes"][0]
    geometry = info["geometry"]
    vertices = geometry["coordinates"]
    if geometry["type"] != "LineString" or not isinstance(vertices, list) or len(vertices) < 2:
        raise ValueError
    for vertex in vertices:
        _point(vertex)
    legs = tuple(_meters(leg["distance"]) for leg in info["legs"])
    waypoints = data["waypoints"]
    if len(legs) != len(points) - 1 or len(waypoints) != len(points):
        raise ValueError
    total = sum(legs)
    if total <= 0 or abs(_meters(info["distance"]) - total) > total * Decimal("0.001"):
        raise ValueError
    for i, waypoint in enumerate(waypoints):
        _point(waypoint["location"])
        offset = _meters(waypoint["distance"])
        if 0 < i < len(points) - 1:
            actual = GEOD.inv(*points[i], *waypoint["location"])[2]
            if offset > 500 or actual > 500:
                raise CoverageError("A fuel stop is more than 500 meters from the routed road.")
    positions = ()
    if annotations:
        lengths = info["legs"][0]["annotation"]["distance"]
        if len(legs) != 1 or len(lengths) != len(vertices) - 1:
            raise ValueError
        cumulative = tuple(accumulate(map(_meters, lengths), initial=Decimal(0)))
        if abs(cumulative[-1] - total) > total * Decimal("0.001"):
            raise ValueError
        positions = tuple(d * total / cumulative[-1] for d in cumulative)
    return Route({"type": "LineString", "coordinates": vertices}, legs, positions)


def fetch_route(points, *, annotations):
    coords = ";".join(f"{lon:.7f},{lat:.7f}" for lon, lat in points)
    url = (f"{settings.OSRM_BASE_URL}/route/v1/driving/{coords}?overview=full&geometries=geojson"
           f"&steps=false&alternatives=false&annotations={'distance' if annotations else 'false'}")
    try:
        data = _request(Request(url, headers={"User-Agent": CLIENT}))
        return _parse(data, points, annotations)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError):
            raise PlanError("routing_timeout", "Routing timed out. Try again shortly.", 504) from exc
        raise PlanError("routing_error", "Routing is unavailable or returned an invalid route. Try again.", 502) from exc


def project_stations(route, stations):
    """Use projected geometry only for the fraction along a segment, never its road length."""
    vertices = route.geometry["coordinates"]
    mid = bisect_left(route.positions, route.distance / 2)
    lon, lat = vertices[mid]
    projection = Transformer.from_crs(
        "EPSG:4326", f"+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m", always_xy=True,
    )
    xy = list(zip(*projection.transform(*zip(*vertices))))
    indices = [i for i, (a, b) in enumerate(pairwise(xy)) if a != b]
    if not indices or not stations:
        return []
    segments = shapely.linestrings([(xy[i], xy[i + 1]) for i in indices])
    pumps = shapely.points(*projection.transform(*zip(*(s.coordinates for s in stations))))
    hits, offsets = shapely.STRtree(segments).query_nearest(pumps, max_distance=CORRIDOR, return_distance=True)
    fractions = shapely.line_locate_point(segments[hits[1]], pumps[hits[0]], normalized=True)
    nearest = {}
    for station_index, segment, fraction, offset in zip(*hits, fractions, offsets):
        i = indices[segment]
        if station_index in nearest and i >= nearest[station_index][0]:
            continue
        start, end = route.positions[i:i + 2]
        position = start + (end - start) * Decimal(str(max(0, min(1, fraction))))
        nearest[station_index] = (i, position, offset)
    ranked = {}
    for index, (_, position, offset) in nearest.items():
        if 0 < position < route.distance:
            station = stations[index]
            rank = (station.price, offset, station.station_id)
            if position not in ranked or rank < ranked[position][0]:
                ranked[position] = (rank, station)
    return [Offer(pos, ranked[pos][1]) for pos in sorted(ranked)]


def _origin(start, stations):
    distance, _, _, station = min(
        (GEOD.inv(*start, *s.coordinates)[2], s.price, s.station_id, s) for s in stations
    )
    if distance > RANGE:
        raise CoverageError("No matched fuel price within 500 miles of the start.")
    return station, Decimal(str(distance))


def _repair(legs, selected, candidates, distance):
    boundaries = [Decimal(0), *(s.position for s in selected), distance]
    additions = []
    for length, (a, b) in zip(legs, pairwise(boundaries)):
        if length <= RANGE:
            continue
        middle = (a + b) / 2
        choice = min((c for c in candidates if a < c.position < b), default=None,
                     key=lambda c: (abs(c.position - middle), c.station.price, c.station.station_id))
        if choice is None:
            raise CoverageError()
        additions.append(choice)
    return sorted(selected + additions, key=lambda s: s.position)


def plan_trip(start, finish, stations):
    origin, offset = _origin(start, stations)
    direct = fetch_route([start, finish], annotations=True)
    candidates = project_stations(direct, stations) if direct.distance > RANGE else []
    estimate = fuel.optimize(direct.distance, candidates, origin.price)
    if not estimate.purchases:
        return direct, estimate, origin, offset

    selected = [p.offer for p in estimate.purchases]
    for attempt in range(2):
        waypoints = [start, *(offer.station.coordinates for offer in selected), finish]
        driven = fetch_route(waypoints, annotations=False)
        if max(driven.legs) <= RANGE:
            offers = [Offer(pos, s.station) for pos, s in zip(accumulate(driven.legs), selected)]
            return driven, fuel.optimize(driven.distance, offers, origin.price), origin, offset
        if attempt == 0:
            selected = _repair(driven.legs, selected, candidates, direct.distance)
    raise CoverageError()
