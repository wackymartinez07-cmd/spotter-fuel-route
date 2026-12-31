import io
import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from planner import catalog, routing
from planner.catalog import Station
from planner.fuel import MILE

PATH = "/api/route/"
START, EARLY, CHEAP, LOW, LATE, END = [(-100, 35), (-99, 35), (-99, 36), (-98, 36), (-97, 36), (-97, 37)]
DIRECT = [START, EARLY, EARLY, CHEAP, LOW, LATE, END]
VIA = [START, (-99.6, 35.2), CHEAP, LOW, (-97.6, 36.5), END]
INJECTION = '<img src=x onerror="alert(1)">'


def station(number, point, price):
    return Station(number, INJECTION if number == 2 else "Sample", "Exit 1", "Town", "OK", point, D(price), "brand_state_ref")


def meters(miles):
    return float(D(str(miles)) * MILE)


def payload(vertices, legs, lengths=None, waypoints=None):
    parts = [{"distance": meters(m)} for m in legs]
    if lengths is not None:
        parts[0]["annotation"] = {"distance": [meters(m) for m in lengths]}
    route = {"geometry": {"type": "LineString", "coordinates": vertices},
             "distance": sum(part["distance"] for part in parts), "legs": parts}
    return {"code": "Ok", "routes": [route], "waypoints": [
        {"location": p, "distance": 0} for p in (waypoints or [vertices[0], vertices[-1]])
    ]}


class Response(io.BytesIO):
    status = 200

    def __init__(self, body):
        super().__init__(json.dumps(body).encode())


def direct():
    return Response(payload(DIRECT, [1200], [300, 0, 170, 230, 260, 240]))


def via(legs=(480, 240, 495)):
    return Response(payload(VIA, legs, waypoints=[START, CHEAP, LOW, END]))


def short(miles=100):
    return Response(payload([START, END], [miles], [miles]))


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RouteTests(SimpleTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.enterContext(self.settings(PRIVATE_DIR=self.folder))
        self.addCleanup(setattr, catalog, "current", catalog.current)
        self.clock = Clock()
        self.enterContext(patch("planner.routing.time", self.clock))
        routing._starts.clear()
        self.addCleanup(routing._starts.clear)
        self.http = self.enterContext(patch("planner.routing.urlopen", side_effect=[]))
        cache.clear()
        self.addCleanup(cache.clear)
        self.stations = [station(i, point, price) for i, (point, price) in
                         enumerate(zip([START, EARLY, CHEAP, LOW, LATE], ["3.50", 4, 3, 2, 5]))]
        self.load(self.stations)

    def load(self, stations):
        from dataclasses import asdict
        data = {
            "postal": [["01001", "First", "Oklahoma", "OK", START], ["01002", "Last", "Oklahoma", "OK", END],
                       ["01003", "Last", "Kansas", "KS", END], ["01004", "Again", "Oklahoma", "OK", START]],
            "stations": [asdict(s) for s in stations], "counts": {"matched": len(stations), "unique": 5},
        }
        (self.folder / "catalog.json").write_text(json.dumps(data, default=str))
        catalog.load_catalog()

    def get(self, **kwargs):
        return self.client.get(PATH, {"start": "First", "finish": "Last, OK"}, **kwargs)

    def error(self, response, status, code, calls):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json()["error"]["code"], code)
        self.assertEqual(response["X-Routing-Calls"], str(calls))
        self.assertEqual(response["X-Route-Cache"], "MISS")
        self.assertNotIn(b"sensitive upstream text", response.content)

    def test_input_errors_and_method_never_route(self):
        for start in ("", "  ", "x" * 101, ["First", "First"], "Toronto, ON", "Last"):
            self.error(self.client.get(PATH, {"start": start, "finish": "First"}), 400, "invalid_location", 0)
        self.error(self.client.get(PATH, {"start": "First"}), 400, "invalid_location", 0)
        self.error(self.client.get(PATH, {"start": "First", "finish": "Again"}), 400, "same_location", 0)
        post = self.client.post(PATH)
        self.error(post, 405, "method_not_allowed", 0)
        self.assertEqual(post["Allow"], "GET")
        (self.folder / "catalog.json").unlink()
        catalog.load_catalog()
        missing = self.get()
        self.error(missing, 503, "catalog_unavailable", 0)
        self.assertIn("prepare_prices", missing.json()["error"]["message"])
        self.http.assert_not_called()

    def test_short_trip_origin_ties_host_specific_map_and_canonical_cache(self):
        self.load(self.stations + [station(8, START, "3.00"), station(7, START, "3.00")])
        self.http.side_effect = [short(500)]
        response = self.get(HTTP_HOST="localhost:8000")
        body = response.json()
        self.assertEqual((response.status_code, response["X-Routing-Calls"], response["X-Route-Cache"]), (200, "1", "MISS"))
        self.assertEqual(body["starting_fuel"]["station"]["station_id"], 7)
        self.assertEqual((body["stops"], body["gallons_used"], body["total_fuel_cost_usd"]), ([], 50, "150.00"))
        self.assertEqual(body["start"]["coordinates"], list(START))
        self.assertEqual(list(body)[-1], "geometry")
        url = urlsplit(body["map_url"])
        self.assertEqual((url.netloc, url.path), ("localhost:8000", "/"))
        self.assertEqual(parse_qs(url.query), {"start": ["First, OK"], "finish": ["Last, OK"]})
        self.assertContains(self.client.get("/?" + url.query), "Plan route")
        hit = self.client.get(PATH + "?" + url.query, HTTP_HOST="127.0.0.1:8000")
        self.assertEqual((hit["X-Route-Cache"], hit["X-Routing-Calls"]), ("HIT", "0"))
        self.assertEqual(urlsplit(hit.json()["map_url"]).netloc, "127.0.0.1:8000")
        self.assertEqual(hit.json()["geometry"], body["geometry"])
        self.assertEqual(self.http.call_count, 1)

    def test_bent_trace_interpolation_earliest_segment_corridor_and_ties(self):
        points = [START, EARLY, EARLY, CHEAP, EARLY, END]
        self.http.side_effect = [Response(payload(points, [900], [100, 0, 400, 150, 250]))]
        route = routing.fetch_route([START, END], annotations=True)
        midpoint = (-99, 35.5)
        offers = routing.project_stations(route, [station(1, (-99.1, 35.5), 1), station(4, midpoint, 4),
                                                    station(3, midpoint, 3), station(2, midpoint, 3),
                                                    station(5, START, 2), station(6, END, 2)])
        self.assertEqual([o.station.station_id for o in offers], [2])
        self.assertAlmostEqual(float(offers[0].position / MILE), 300, delta=0.05)

    def test_real_leg_repricing_and_output_geometry(self):
        self.http.side_effect = [direct(), via()]
        response = self.get()
        self.assertEqual((response.status_code, response["X-Routing-Calls"]), (200, "2"))
        data = response.json()
        self.assertEqual(data["geometry"]["coordinates"], list(map(list, VIA)))
        self.assertEqual((data["distance_miles"], data["gallons_used"]), (1215, 121.5))
        self.assertEqual([(s["station_id"], s["mile"], s["gallons"], s["cost_usd"]) for s in data["stops"]],
                         [(2, 480, 22, "66.00"), (3, 720, 49.5, "99.00")])
        self.assertEqual((data["en_route_cost_usd"], data["total_fuel_cost_usd"]), ("165.00", "340.00"))
        self.assertEqual(data["stops"][0]["name"], INJECTION)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertNotContains(self.client.get(data["map_url"]), INJECTION)
        for call, expected, annotations in zip(self.http.call_args_list, [[START, END], [START, CHEAP, LOW, END]], ["distance", "false"]):
            request = call.args[0]
            url = urlsplit(request.full_url)
            self.assertEqual([tuple(map(float, p.split(","))) for p in url.path.split("/")[-1].split(";")], expected)
            self.assertEqual(parse_qs(url.query)["annotations"], [annotations])
            self.assertEqual(call.kwargs["timeout"], 8)
            self.assertIn("FuelRoute/1.0", request.get_header("User-agent"))
        self.assertEqual(self.clock.now, 1)

    def test_one_repair_inserts_every_missing_waypoint_and_skips_zero_buys(self):
        points = [START, EARLY, CHEAP, LOW, LATE, END]
        self.http.side_effect = [direct(), via([510, 240, 505]),
                                 Response(payload(points, [300, 180, 240, 260, 235], waypoints=points))]
        response = self.get()
        self.assertEqual((response.status_code, response["X-Routing-Calls"]), (200, "3"))
        self.assertEqual([s["mile"] for s in response.json()["stops"]], [480, 720])
        self.assertEqual(response.json()["distance_miles"], 1215)
        self.assertEqual(self.http.call_count, 3)

    def test_final_long_leg_or_gap_without_candidate_is_infeasible(self):
        points = [START, EARLY, CHEAP, LOW, END]
        self.http.side_effect = [direct(), via([510, 240, 490]),
                                 Response(payload(points, [300, 501, 240, 490], waypoints=points)),
                                 direct(), via([480, 501, 490])]
        self.error(self.get(), 422, "insufficient_coverage", 3)
        self.error(self.get(), 422, "insufficient_coverage", 2)
        self.assertEqual(self.http.call_count, 5)

    def test_missing_origin_price_gap_and_distant_snap(self):
        self.load([station(8, (-71, 41), 2)])
        self.error(self.get(), 422, "insufficient_coverage", 0)
        self.load(self.stations[:1])
        self.http.side_effect = [short(500.001)]
        self.error(self.get(), 422, "insufficient_coverage", 1)
        self.load(self.stations)
        body = payload(VIA, [480, 240, 495], waypoints=[START, CHEAP, LOW, END])
        body["waypoints"][1]["distance"] = 500.1
        self.http.side_effect = [direct(), Response(body)]
        self.error(self.get(), 422, "insufficient_coverage", 2)

    def test_bad_provider_responses_never_cached(self):
        def http_error(code, name):
            return HTTPError("https://example.org", code, "reason", {"Retry-After": "17"},
                             Response({"code": name, "message": "sensitive upstream text"}))
        self.http.side_effect = [http_error(400, "NoRoute"), Response({"code": "NoSegment"}),
                                 http_error(429, "TooManyRequests"), http_error(500, "Error"),
                                 URLError(TimeoutError()), TimeoutError(), URLError("sensitive upstream text"),
                                 Response({"code": "Ok", "routes": []}), short()]
        for status, code in [(422, "no_route"), (422, "no_route"), (429, "rate_limited"), (502, "routing_error"),
                             (504, "routing_timeout"), (504, "routing_timeout"), (502, "routing_error"), (502, "routing_error")]:
            response = self.get()
            self.error(response, status, code, 1)
            if status == 429:
                self.assertEqual(response["Retry-After"], "17")
        self.assertEqual(self.get().json()["total_fuel_cost_usd"], "35.00")

    def test_geometry_distance_validation_and_small_rounding_drift(self):
        invalid = [payload([START, END], [100], []), payload([START, END], [100], [99]),
                   payload([START, END], [0], [0]), payload([START, END], [-1], [-1]),
                   payload([START, (181, 35)], [100], [100]), payload([START, END], [100], [float("nan")]),
                   payload([START, END], [50, 50], [100])]
        self.http.side_effect = [*(Response(b) for b in invalid), Response(payload([START, END], [100], [99.99]))]
        for _ in invalid:
            self.error(self.get(), 502, "routing_error", 1)
        self.assertEqual(self.get().json()["distance_miles"], 100)

    def test_rolling_request_budget_counts_only_outbound_starts(self):
        self.http.side_effect = [Response({"code": "NoRoute"}) for _ in range(10)] + [short()]
        for _ in range(10):
            self.error(self.get(), 422, "no_route", 1)
        response = self.get()
        self.error(response, 429, "rate_limited", 0)
        self.assertEqual(response["Retry-After"], "51")
        self.assertEqual(self.http.call_count, 10)
        self.clock.now = 60
        self.assertEqual(self.get().status_code, 200)
