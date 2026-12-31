# Fuel Route

Plan a US drive, see where to buy fuel and open the route on a map. This is a local Django app, not a hosted service. You need Python 3.14, [uv](https://docs.astral.sh/uv/) and the **original assessment CSV**. The prices and derived catalog are intentionally not in Git.

```sh
uv sync --locked --python 3.14
mkdir -p -m 700 .private
# Put fuel-prices-for-be-assessment.csv in .private/ before continuing.
uv run --locked python manage.py prepare_prices .private/fuel-prices-for-be-assessment.csv
uv run --locked python manage.py runserver 127.0.0.1:8000 --noreload
```

In [Bruno](https://www.usebruno.com/), choose **Open Collection**, select the `bruno` folder and send **Cross-country** first. Follow `map_url` in the JSON response to see the route and select a numbered stop. You can also [open the map directly](http://127.0.0.1:8000/?start=Los%20Angeles%2C%20CA&finish=Chicago%2C%20IL) or run:

```sh
curl -fsSG http://127.0.0.1:8000/api/route/ \
  --data-urlencode 'start=Los Angeles, CA' --data-urlencode 'finish=Chicago, IL'
```

## What the response means

`GET /api/route/` takes one `start` and one `finish`, each up to 100 characters. Use `City, ST`, `City, State` or a five-digit ZIP code, including leading zeroes. A bare city must identify one state. Only the 50 states and DC are supported. Endpoints are approximate postal points, not street addresses. For multi-ZIP cities the app picks the postal point nearest the coordinate-wise median.

- `geometry` is the **driven** GeoJSON LineString, in longitude, latitude order. Each stop includes its OPIS ID, quoted price, match method, road mile, gallons to buy and charge.
- The vehicle leaves with **50 gallons**, gets **10 mpg** and can travel **500 miles**. `gallons_used` measures the whole trip. `starting_fuel.cost_usd` values only the initial fuel consumed, at the nearest matched station's price. Its distance from the start is geographic, not a detour.
- `en_route_cost_usd` is cash spent at stops. `total_fuel_cost_usd` adds the starting estimate. A 100-mile trip at $3.50/gal costs $35.00 even though no money changes hands on the road. Each charge rounds half-up to cents before addition. Prices and dollar amounts are strings; miles and gallons are numbers rounded to three decimals.
- A `400` indicates bad or identical endpoints. A `422` means no drivable route or insufficient coverage, including no starting quote within 500 miles. `429` includes `Retry-After`. Check the import on `503`; `502` and `504` mean routing failed or timed out. Failures return `error.code` and `error.message`, never a guessed plan.

## Finding stops without exceeding 500 miles

![Offline price matching feeds Django. Cache misses use OSRM, with extra calls for selected stops and at most one repair before the 500-mile leg check.](docs/route.svg)

The first OSRM request returns road geometry and distances between vertices. On trips over 500 miles, [pyproj](https://github.com/pyproj4/pyproj) projects the trace into meters and [Shapely](https://github.com/shapely/shapely) finds matched stations within two miles of it. The planner uses each station's position along its nearest segment and the segment's reported road length to estimate the mile of the stop.

A reverse stack finds the next cheaper offer: buy just enough to reach it, or fill up if it is out of range. The destination acts like a free offer.

One more call routes through all selected stops together. If a detour makes a leg too long, the planner tries one additional waypoint per long leg near its midpoint in a single final call. It rejects a remaining gap or a pump snapped more than 500 meters from the road. Purchases are recalculated from the verified legs, not the initial projection. The price rule minimizes purchases for the fixed sequence, **not** across every possible road or station. Detours, incomplete matches and the bounded repair can rule out trips that another route could cover. OSRM's driving profile does not check truck restrictions.

<details>
<summary>Regenerate the architecture diagram</summary>

The [editable model](docs/route.architecture.json) uses [Archify 3.3.5](https://github.com/tt-a1i/archify/tree/v3.3.5/archify) ([notices](docs/licenses/archify/)). It is separate from the interactive trip map. With `ARCHIFY` pointing to the pinned renderer's `archify` directory and its browser prerequisites installed, run from the project root:

```sh
mkdir -p .archify
cd .archify
node "$ARCHIFY/bin/archify.mjs" finalize architecture ../docs/route.architecture.json route.html --quality showcase --out-dir review --json
node "$ARCHIFY/bin/export-svg.mjs" route.html route.svg light
```

Review the passing receipt and open `route.html` locally. Inspect `route.svg` before copying it to `docs/`. Neither the HTML viewer nor the renderer is needed to run Django.

</details>

## Local data and privacy

The import downloads [GeoNames US postal data](https://download.geonames.org/export/zip/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) and eight [All The Places](https://alltheplaces.xyz/) chain extracts (CC0, December 26, 2026). It caches these references locally, then matches prices offline. Run the same import again and restart the server to refresh the catalog. An unsuccessful import leaves the last valid catalog in place.

An OPIS ID with a consistent physical location gets its lowest quote. A numeric store reference must be unique within its brand and state and agree with the city. A fallback needs an unambiguous brand, city and state with no conflicting number or competing price location. Unmatched, ambiguous and invalid records are excluded; **city centers are never used as pumps**. The map reports coverage for the current import. These are historical quotes, not current pump prices.

The CSV stays local. [OSRM](https://project-osrm.org/) receives coordinates, not names or prices. The browser loads [Leaflet](https://leafletjs.com/) from jsDelivr and requests visible [map tiles](https://operations.osmfoundation.org/policies/tiles/) from OpenStreetMap. Road and map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) ([ODbL](https://opendatacommons.org/licenses/odbl/)); [fix the map](https://www.openstreetmap.org/fixthemap).

Keep the development server on loopback. No database, account or API key is needed. The [public routing demo](https://github.com/Project-OSRM/osrm-backend/wiki/Api-usage-policy) is best effort. Calls are serialized with an eight-second timeout, at least one second apart and at most ten starts per rolling minute per process. Set `OSRM_BASE_URL` before starting to use your own compatible server. Successful plans are cached in process for 15 minutes, up to 16 entries. `X-Route-Cache` and `X-Routing-Calls` show what happened on this request. Browser tiles do not count as routing calls.

## Checks

```sh
uv run --locked python manage.py check
uv run --locked python manage.py test planner.tests
```

The offline tests use synthetic prices and intercept only HTTP and time. An independent exhaustive solver checks 27,307 small routes. For a **live** check with the imported CSV, start a fresh server and run the collection in sequence (Node 24 and npm):

```sh
(cd bruno && npx --yes --package=@usebruno/cli@4.4.0 bru run --delay 1100)
```

The four requests check a multi-stop trip, a cache hit, a short trip and a location outside the US. They check ranges and the cost split without pinning live prices.
