"""Private price import, public reference downloads and in-memory location lookup."""
import csv
import io
import json
import math
import os
import re
import tempfile
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from pathlib import Path
from statistics import median
from urllib.request import Request, urlopen

from django.conf import settings

from .errors import PlanError

POSTAL_URL = "https://download.geonames.org/export/zip/US.zip"
PLACES_URL = "https://alltheplaces-data.openaddresses.io/runs/2026-12-26-13-32-33/output/"
SOURCES = (
    "pilot_flying_j", "loves_us", "travelcenters_of_america_us", "kwik_trip",
    "quiktrip_us", "maverik", "sheetz", "speedway_us",
)
STATES = frozenset("""AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI
                     MN MO MS MT NC ND NE NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT
                     VA VT WA WI WV WY""".split())
COLUMNS = ["OPIS Truckstop ID", "Truckstop Name", "Address", "City", "State", "Rack ID", "Retail Price"]
BRANDS = {
    "pilot": "pilot", "flying j": "flying j", "one9": "one9", "one 9": "one9",
    "loves": "loves", "ta": "ta", "travelcenters of america": "ta", "petro": "petro",
    "kwik trip": "kwik trip", "kwik star": "kwik star", "quiktrip": "quiktrip",
    "maverik": "maverik", "sheetz": "sheetz", "speedway": "speedway",
}
MAX_SOURCE = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Location:
    label: str
    coordinates: tuple[float, float]


@dataclass(frozen=True, slots=True)
class Station:
    station_id: int
    name: str
    address: str
    city: str
    state: str
    coordinates: tuple[float, float]
    price: Decimal
    match_method: str


@dataclass(frozen=True, slots=True)
class Place:
    brand: str
    city: str
    state: str
    ref: int | None
    coordinates: tuple[float, float]


def _key(value):
    return re.sub(r"[\W_]+", " ", value.casefold().translate(str.maketrans("", "", "'’."))).strip()


def _brand(name):
    key = _key(name)
    return next((brand for token, brand in BRANDS.items() if key == token or key.startswith(token + " ")), None)


def _point(lon, lat):
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError("invalid WGS84 coordinates")
    return lon, lat


def _postal(data):
    rows = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.getinfo("US.txt").file_size > MAX_SOURCE:
            raise ValueError("oversize US.txt")
        with archive.open("US.txt") as source:
            for line in io.TextIOWrapper(source, encoding="utf-8"):
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) != 12 or fields[0] != "US":
                    raise ValueError("expected 12 US postal fields")
                code, city, state_name, state = fields[1:5]
                if state not in STATES:
                    continue
                if not re.fullmatch(r"[0-9]{5}", code) or not city or not state_name:
                    raise ValueError("missing postal location")
                rows.append((code, city, state_name, state, _point(float(fields[10]), float(fields[9]))))
    return rows


def _places(data):
    collection = json.loads(data)
    if collection["type"] != "FeatureCollection" or not isinstance(collection["features"], list):
        raise ValueError("expected a GeoJSON FeatureCollection")
    places = []
    for feature in collection["features"]:
        props, geometry = feature["properties"], feature["geometry"]
        if not geometry or geometry["type"] != "Point" or props.get("addr:country") != "US":
            continue
        state = props.get("addr:state")
        city = _key(props.get("addr:city") or "")
        brand = _brand(props.get("brand") or "")
        if not city or state not in STATES or not brand:
            continue
        ref = str(props.get("ref", "")).strip()
        places.append(Place(brand, city, state, int(ref) if ref.isdecimal() else None,
                            _point(*geometry["coordinates"])))
    return places


def _save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
        tmp.write(data)
        tmp.close()
        os.replace(tmp.name, path)


def _reference(url, parse):
    path = settings.PRIVATE_DIR / url.rsplit("/", 1)[1]
    errors = (ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile, OSError, HTTPException)
    if path.is_file() and path.stat().st_size <= MAX_SOURCE:
        try:
            if records := parse(path.read_bytes()):
                return records
        except errors:
            pass  # A damaged public cache entry can be replaced from its fixed source.
    try:
        request = Request(url, headers={"User-Agent": "FuelRoute/1.0"})
        with urlopen(request, timeout=20) as response:
            data = response.read(MAX_SOURCE + 1)
            size = int(response.headers.get("Content-Length", len(data)))
            if response.status != 200 or len(data) > MAX_SOURCE or len(data) != size:
                raise ValueError("incomplete or oversize response")
        records = parse(data)
        if not records:
            raise ValueError("no usable records")
    except errors as exc:
        raise ValueError(f"Could not load {path.name}: {exc}") from exc
    _save(path, data)
    return records


def _quotes(path, counts):
    groups = defaultdict(list)
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if reader.fieldnames != COLUMNS:
            raise ValueError("Expected CSV header: " + ",".join(COLUMNS))
        for row in reader:
            counts["rows"] += 1
            try:
                if None in row or not all(v and v.strip() for v in row.values()):
                    raise ValueError
                number, name, address, city, state, _, original = (row[c].strip() for c in COLUMNS)
                price = Decimal(original)
                if (not number.isdecimal() or state not in STATES or not price.is_finite()
                        or price <= 0 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", original)):
                    raise ValueError
            except (ValueError, InvalidOperation):
                counts["invalid"] += 1
                continue
            groups[int(number)].append((price, name, address, city, state))
    counts["unique"] = len(groups)
    if not groups:
        raise ValueError("CSV contains no usable quotes.")
    return groups


def _match(groups, places, counts):
    refs, cities = defaultdict(list), defaultdict(list)
    for place in places:
        if place.ref is not None:
            refs[place.brand, place.state, place.ref].append(place)
        cities[place.brand, place.state, place.city].append(place)

    candidates = {}
    demand = Counter()
    for number, quotes in groups.items():
        if len({(_key(a), _key(c), s) for _, _, a, c, s in quotes}) != 1:
            counts["invalid"] += len(quotes)
            continue
        counts["duplicate"] += len(quotes) - 1
        price, name, address, city, state = min(quotes)
        brands = {b for _, alias, *_ in quotes if (b := _brand(alias))}
        numbers = {int(n) for _, alias, *_ in quotes for n in re.findall(r"#\s*([0-9]+)\b", alias)}
        for brand in brands:
            demand[brand, state, _key(city)] += 1
        if not brands:
            counts["unmatched"] += 1
        elif len(brands) != 1 or len(numbers) > 1:
            counts["ambiguous"] += 1
        else:
            key = (brands.pop(), state, _key(city))
            candidates[number] = (key, next(iter(numbers), None), name, address, city, price)

    stations = []
    for number, (key, ref, name, address, city, price) in candidates.items():
        brand, state, city_key = key
        matches = refs.get((brand, state, ref), [])
        if matches:
            if len(matches) != 1 or matches[0].city != city_key:
                counts["ambiguous"] += 1
                continue
            method = "brand_state_ref"
        else:
            matches = cities.get(key, [])
            if not matches:
                counts["unmatched"] += 1
                continue
            if (len(matches) != 1 or demand[key] != 1
                    or ref is not None and matches[0].ref not in (None, ref)):
                counts["ambiguous"] += 1
                continue
            method = "brand_city_state"
        stations.append(Station(number, name, address, city, state, matches[0].coordinates, price, method))
    counts["matched"] = len(stations)
    return stations


def prepare_prices(path):
    counts = Counter(dict.fromkeys(("rows", "invalid", "duplicate", "unique", "unmatched", "ambiguous", "matched"), 0))
    groups = _quotes(path, counts)
    settings.PRIVATE_DIR.mkdir(mode=0o700, exist_ok=True)
    postal = _reference(POSTAL_URL, _postal)
    places = (p for name in SOURCES for p in _reference(PLACES_URL + name + ".geojson", _places))
    stations = _match(groups, places, counts)
    if not stations:
        raise ValueError("No quotes matched a reliable US station location.")
    data = {"postal": postal, "stations": [asdict(s) for s in stations], "counts": counts}
    _save(settings.PRIVATE_DIR / "catalog.json", json.dumps(data, default=str, separators=(",", ":")).encode())
    return counts


class Catalog:
    def __init__(self, data):
        self.stations = tuple(Station(**{**s, "coordinates": tuple(s["coordinates"]), "price": Decimal(s["price"])})
                              for s in data["stations"])
        self.counts = data["counts"]
        self.locations = {}
        self.bare = defaultdict(list)
        groups = defaultdict(list)
        for code, city, state_name, state, point in data["postal"]:
            self.locations[code] = Location(code, tuple(point))
            groups[_key(city), state].append((code, city, state_name, point))
        for (key, state), entries in groups.items():
            x, y = (median(row[3][i] for row in entries) for i in (0, 1))
            _, city, state_name, point = min(entries, key=lambda row: (math.dist(row[3], (x, y)), row[0]))
            location = Location(f"{city}, {state}", tuple(point))
            self.locations[f"{key} {state.lower()}"] = location
            self.locations[f"{key} {_key(state_name)}"] = location
            self.bare[key].append(location)

    def resolve(self, value):
        key = _key(value)
        if key in self.locations:
            return self.locations[key]
        choices = self.bare.get(key, [])
        if len(choices) == 1:
            return choices[0]
        if choices:
            options = "; ".join(sorted(place.label for place in choices))
            raise PlanError("invalid_location", f"Include a state. Choose from: {options}.", 400)
        raise PlanError("invalid_location", "Enter a US city and state or a five-digit US ZIP code.", 400)


current = None


def load_catalog():
    """Called at server startup. A missing import must not prevent running the setup command."""
    global current
    try:
        with (settings.PRIVATE_DIR / "catalog.json").open(encoding="utf-8") as source:
            current = Catalog(json.load(source))
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation):
        current = None
