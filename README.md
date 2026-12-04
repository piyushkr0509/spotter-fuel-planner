# Spotter fuel route planner

A Django 6.1.4 API that returns a driving route, a fuel purchase plan, and the estimated amount paid at each stop. The vehicle gets **10 mpg** and has a **50-gallon tank**, giving it a maximum range of **500 miles**.

## Run the review demo

Use Python 3.12 or newer.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py runserver
```

Open <http://127.0.0.1:8000/> for the route map, or import [`docs/spotter.postman_collection.json`](docs/spotter.postman_collection.json) into Postman. The default Postman `base_url` is `http://127.0.0.1:8000`. The map draws the returned GeoJSON on bundled Census state outlines using local Leaflet assets. The review map works offline.

```sh
curl -sS http://127.0.0.1:8000/api/v1/fuel-plans \
  -H 'Content-Type: application/json' \
  -d '{"start":"Chicago, IL","finish":"Denver, CO","demo":"chicago-denver"}'
```

`GET /api/v1/demo-cases` lists the preset endpoints. Each request with `demo` explicitly selected uses a fixture and makes zero upstream requests. The review demo needs only the files in this repository.

| Demo | Expected result |
| --- | --- |
| `chicago-denver` | Captured OSRM road itinerary with about 1,004.6 road miles, two fuel stops, and **$182.53** in estimated purchases. |
| `regression` | Synthetic 1,000-mile case that buys 5 and 45 gallons for **$110**. Its road geometry and station details are invented. |
| `gap` | Recorded 1,135.6-mile Los Angeles–Seattle route. Six eligible stations fall within the two-mile corridor, with the first at mile 898.1. The API returns HTTP 422 and the recorded route. The result applies to the matched catalog on this itinerary. |

```sh
curl -sS http://127.0.0.1:8000/api/v1/demo-cases
curl -sS http://127.0.0.1:8000/api/v1/fuel-plans \
  -H 'Content-Type: application/json' \
  -d '{"start":"Chicago, IL","finish":"Denver, CO","demo":"regression"}'
curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:8000/api/v1/fuel-plans \
  -H 'Content-Type: application/json' \
  -d '{"start":"Los Angeles, CA","finish":"Seattle, WA","demo":"gap"}'
```

## Use live routing

1. Obtain a free [Geoapify API key](https://www.geoapify.com/pricing/) or [openrouteservice API key](https://openrouteservice.org/plans/). Create a local `.env` from the template and set `GEOAPIFY_API_KEY` or `ORS_API_KEY` there. `.env` is ignored by Git. Shell variables take precedence over file values. The app uses Geoapify when both provider keys are set.

   ```sh
   cp -n .env.example .env
   ```
2. Import the provided assessment CSV. The command joins the original prices to the bundled offline station matches by OPIS ID and prints the number of eligible stations.

   ```sh
   .venv/bin/python manage.py import_stations /path/to/fuel-prices-for-be-assessment.csv
   ```

3. Restart Django after editing `.env` and omit `demo` from your request.

```sh
curl -sS http://127.0.0.1:8000/api/v1/fuel-plans \
  -H 'Content-Type: application/json' \
  -d '{"start":"Chicago, IL","finish":"Denver, CO","starting_fuel_gallons":50}'
```

Both endpoints accept a `"City, ST"` lookup from the bundled Census place list or `{"latitude":41.8781,"longitude":-87.6298}`. Use coordinates for a street address or a city that cannot be resolved uniquely. Coordinate validation uses simplified state boundaries and can be imprecise near coastlines or borders. `starting_fuel_gallons` accepts a number from 0 through 50 and defaults to a full tank. Arriving with an empty tank is permitted in this model. Fuel already in the tank contributes to gallons consumed. The spend total adds each purchase rounded to cents.

## API response

| Field | Contents |
| --- | --- |
| `status` | `planned` (200), `no_verified_fuel_plan` (422), or `provider_failure` (503). Invalid input returns `invalid_request` (400). |
| `route` | GeoJSON FeatureCollection for the route and fuel stop markers |
| `legs` | Ordered road segments between waypoints with distance, fuel consumed, and remaining fuel |
| `stops` | Station identity, coordinates, road milepost, price, gallons bought, and estimated spend |
| `totals` | Road miles, gallons consumed and purchased, estimated spend, and arrival fuel |
| `verification` | Verification result and the scope of the checks |
| `upstream_request_count`, `latency_ms`, `data_mode` | Actual provider calls, server elapsed time, and `live` or `fixture` |

A trip can have a valid road route without a verified fuel plan. The response distinguishes that outcome from provider failure. A `no_verified_fuel_plan` result can reflect missing station coverage or a candidate itinerary that could not be verified.

`road_verified` means the planner used live road legs and checked station access against the provider response. `fixture_verified` means the same calculations ran against the saved case, which may contain captured or synthetic data. `no_purchase_required` means the base route fits within the starting fuel range. Opening hours, price freshness, and access onto a private forecourt are outside the verification scope.

## How the planner works

1. Resolve endpoints locally and request the driving route. Load only eligible stations with usable station-level coordinates. The price CSV has no coordinates and includes aliases and records outside the US. Import resolves aliases by OPIS ID, uses the median of distinct prices for an ID, and keeps unresolved or ambiguous locations out of the optimizer.
2. Use a route segment grid to find stations near the route. Project each nearby station onto ordered road mileage. Proximity selects candidates. The next routing pass checks the selected itinerary using returned road legs, waypoint snap offsets, and station access road classes.
3. At each candidate, buy enough to reach the first strictly cheaper station within range. When each reachable station charges at least as much, fill the tank up to the amount needed to finish. Use the destination as the terminal and account for fuel carried between stops. A monotonic stack finds the next cheaper station for all candidates in a single linear pass.
4. Route through the selected stops and recompute fuel and spend from the returned road distances. A trip covered by the starting tank can finish with one directions call. Trips requiring fuel generally use two, and the request budget caps the planner at three attempted directions calls.

The minimum-cost claim applies to the ordered station candidates and their modeled miles on a fixed route. Road verification establishes range feasibility for the returned itinerary and updates the price estimate for that geometry. Station coverage, snap tolerance, price snapshot age, and a fixed base route limit what can be concluded about other possible itineraries. With the supplied CSV, the import yielded **1,671 eligible stations out of 6,626 U.S. station IDs**, across 44 states. The application excludes stations without a confident coordinate match, so some routes have incomplete coverage.

## Verify and refresh the demo

```sh
.venv/bin/python manage.py test
.venv/bin/python scripts/verify_demo.py
```

The optimizer tests include partial purchases, fractional distances across the 500-mile limit, an empty departure with fuel available at mile zero, and a small independent exhaustive cost check. `verify_demo.py` exercises the three fixture API responses and checks that playback makes zero upstream calls.

To refresh the recorded fixtures after importing the assessment CSV, run the capture modules from the project root. Capture uses OSRM and may produce different routes as the road data changes. The Chicago–Denver preparation makes two routing calls and reads two OSM map extracts for road-class evidence. The Los Angeles–Seattle preparation makes one routing call and checks the eligible catalog against the resulting route.

```sh
.venv/bin/python -m scripts.capture_road_demo
.venv/bin/python -m scripts.capture_gap_demo
.venv/bin/python scripts/build_regression_fixture.py
```

See the [data sources and rebuild instructions](data/SOURCES.md) and the [Loom walkthrough outline](docs/loom-script.md).

## Stress tests

```sh
.venv/bin/python scripts/stress_test.py --requests 400 --workers 8
```

This runs malformed-input checks and concurrent local HTTP requests with external routing blocked. The [December 4 stress report](docs/stress-test-report.md) includes fixes, before/after measurements, import concurrency checks, and an optional full-catalog recorded-response benchmark. The catalog snapshot refreshes when the SQLite database or its WAL changes and is bypassed inside transactions.
