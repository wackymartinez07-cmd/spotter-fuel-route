from decimal import Decimal, ROUND_HALF_UP
from threading import Lock
from urllib.parse import urlencode

from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse

from . import catalog, routing
from .errors import PlanError
from .fuel import MILE

_compute = Lock()


def _error(error):
    response = JsonResponse({"error": {"code": error.code, "message": str(error)}}, status=error.status)
    if error.status == 405:
        response["Allow"] = "GET"
    if error.retry_after:
        response["Retry-After"] = str(error.retry_after)
    return response


def _get_only(request):
    if request.method != "GET":
        raise PlanError("method_not_allowed", "Use GET for this endpoint.", 405)


def index(request):
    try:
        _get_only(request)
    except PlanError as exc:
        return _error(exc)
    counts = catalog.current.counts if catalog.current else None
    return render(request, "planner/index.html", {"counts": counts})


def _value(request, name):
    values = request.GET.getlist(name)
    if len(values) != 1 or not values[0].strip() or len(values[0]) > 100:
        raise PlanError("invalid_location", f"Provide one {name} location of 1–100 characters.", 400)
    return values[0]


def _number(value):
    return float(value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))


def _station(station):
    return {
        "station_id": station.station_id, "name": station.name, "address": station.address,
        "city": station.city, "state": station.state, "coordinates": station.coordinates,
        "match_method": station.match_method,
    }


def _trip(start, finish, stations):
    route, fuel, origin, offset = routing.plan_trip(start, finish, stations)
    return {
        "distance_miles": _number(route.distance / MILE),
        "gallons_used": _number(fuel.gallons),
        "starting_fuel": {
            "station": _station(origin), "price_per_gallon": str(origin.price),
            "cost_usd": str(fuel.initial_cost), "distance_from_start_miles": _number(offset / MILE),
        },
        "stops": [
            {
                **_station(p.offer.station), "mile": _number(p.offer.position / MILE),
                "gallons": _number(p.gallons), "price_per_gallon": str(p.offer.station.price),
                "cost_usd": str(p.cost),
            } for p in fuel.purchases
        ],
        "en_route_cost_usd": str(fuel.cash), "total_fuel_cost_usd": str(fuel.total),
        "geometry": route.geometry,
    }


def _cached_trip(start, finish, stations):
    key = f"route:{start[0]},{start[1]}:{finish[0]},{finish[1]}"
    trip = cache.get(key)
    if trip is None:
        with _compute:
            trip = cache.get(key)
            if trip is None:
                trip = _trip(start, finish, stations)
                cache.set(key, trip)
                return trip, "MISS"
    return trip, "HIT"


def route(request):
    routing.calls.set(0)
    status = "MISS"
    try:
        _get_only(request)
        first, last = _value(request, "start"), _value(request, "finish")
        source = catalog.current
        if source is None:
            raise PlanError("catalog_unavailable", "Run uv run --locked python manage.py prepare_prices "
                            ".private/fuel-prices-for-be-assessment.csv and restart the server.", 503)
        start, finish = source.resolve(first), source.resolve(last)
        if start.coordinates == finish.coordinates:
            raise PlanError("same_location", "Choose different start and finish locations.", 400)
        trip, status = _cached_trip(start.coordinates, finish.coordinates, source.stations)
        query = urlencode({"start": start.label, "finish": finish.label})
        geometry = trip.pop("geometry")  # LocMemCache returns a fresh deserialized value.
        response = JsonResponse({
            "start": {"label": start.label, "coordinates": start.coordinates},
            "finish": {"label": finish.label, "coordinates": finish.coordinates},
            **trip, "map_url": request.build_absolute_uri(reverse("index") + "?" + query),
            "geometry": geometry,
        }, json_dumps_params={"separators": (",", ":")})
    except PlanError as exc:
        response = _error(exc)
    response["X-Routing-Calls"] = str(routing.calls.get())
    response["X-Route-Cache"] = status
    return response
