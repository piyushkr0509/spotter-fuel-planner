# Authenticated live verification on December 3, 2026

The Chicago–Denver request succeeded using Geoapify and the complete imported station catalog. The API returned HTTP 200, `data_mode=live`, and `verification.status=road_verified`.

## Provider configuration

The approved “Spotter take-home” Geoapify project is on the Free plan. Its API key is saved in the project `.env` with owner-only mode `0600`. Django loads that ignored file with shell environment variables taking precedence. The active adapter is `GeoapifyAdapter`. Credentials are absent from the response and sanitized evidence.

This run used Django 6.1.4, Python 3.12.8, and SQLite. The full import contains 6,626 U.S. stations and 1,671 eligible coordinate matches across 44 states. All imported IDs, median prices, conflicts, and matched provenance reconciled to the CSV and coordinate artifact. The catalog has 487 price conflicts, two ambiguous records, and 4,953 unmatched records. SQLite `quick_check` passed.

## Live request and timing

Exactly one authenticated live API HTTP request was made with these inputs. There was no `demo` field.

```sh
curl --silent --show-error --max-time 35 --retry 0 \
  http://127.0.0.1:8000/api/v1/fuel-plans \
  -H 'Content-Type: application/json' \
  -d '{"start":"Chicago, IL","finish":"Denver, CO","starting_fuel_gallons":50}'
```

| Measurement | Observed result |
| --- | --- |
| API HTTP status | 200 |
| Provider and verification | `geoapify`, `road_verified` |
| API HTTP requests | 1 |
| Upstream routing HTTP requests | 2 |
| Base route request | HTTP 200, 6,461.56 ms |
| Stopover route request | HTTP 200, 8,639.06 ms |
| Alternate itinerary attempts | 0 |
| API processing time | 15,245.78 ms |
| End-to-end HTTP elapsed time | 15,255.589 ms |

These are individual observations. The API called Geoapify for one base route and one route through the selected stations. There were no per-station provider calls or retries. A later independent road-access audit made two OSM map reads and zero additional routing requests. Thus the planner used two upstream requests, and the independent external evidence check used two more reads.

The response and request measurements are saved in [authenticated-live-response.json](evidence/authenticated-live-response.json) and [authenticated-live-metrics.json](evidence/authenticated-live-metrics.json). The earlier HTTP 503 configuration-failure files remain historical evidence from before the key was configured.

## Chosen stops and fuel ledger

The planner selected KWIK STAR #932, OPIS 70333, and ONE9 #901, OPIS 6093, from the full eligible catalog. The two-station OSRM sample was not used in this request.

Starting fuel is 50 gallons, tank capacity is 50 gallons, and consumption is 10 miles per gallon. Each row shows the road leg into its destination.

| Destination | Road miles | Fuel arriving | Gallons bought | Fuel after purchase | Dataset-estimated price per gallon | Estimated purchase spend |
| --- | --- | --- | --- | --- | --- | --- |
| KWIK STAR #932, OPIS 70333 | 329.813266 | 17.018673 | 32.981327 | 50.000000 | $2.95900000 | $97.59 |
| ONE9 #901, OPIS 6093 | 341.983442 | 15.801656 | 18.417194 | 34.218849 | $2.96566666 | $54.62 |
| Denver | 342.188494 | 0.000000 | 0.000000 | 0.000000 | — | $0.00 |

The returned road itinerary totals **1,013.985201 miles**, consumes **101.398520 gallons**, purchases **51.398520 gallons**, and has **$152.21** in estimated purchases. Initial onboard fuel has no additional purchase cost. Fuel and mile displays are rounded to six decimals independently. Feasibility and optimization use the unrounded quantities, and the spend total sums the two transactions rounded to cents.

All three road legs are within the 500-mile maximum range. The final ledger carries fuel across both stops and reaches Denver with zero gallons in the model. Prices are estimates from the supplied snapshot, using the median of distinct valid observations per OPIS ID. The optimizer's minimum-cost claim applies to its ordered candidates and modeled route miles. Re-routing can change the best station set, and unmatched stations are outside the candidate set.

## Incoming and outgoing access-road verification

Both sides of each station were checked using the actual stopover geometry. Geoapify classified each incident terminal step as `service_other`. The endpoints were within the configured 0.05-mile tolerance of their station pins.

An independent check matched each terminal edge's two endpoints and midpoint to current OSM ways tagged `highway=service`. Coordinates below use longitude, latitude order. The complete point and edge evidence is in [authenticated-live-access.json](evidence/authenticated-live-access.json).

| Station | Incoming and outgoing endpoint | Offset from station pin on each side | Incoming OSM way | Outgoing OSM way | Maximum incoming/outgoing edge deviation from mapped road |
| --- | --- | --- | --- | --- | --- |
| KWIK STAR #932 | `[-93.463944, 41.662678]` | 7.568563 m | 1347233826, version 1, `highway=service` | 1347233820, version 1, `highway=service` | 0.044 m / 0.023 m |
| ONE9 #901 | `[-99.381501, 40.692089]` | 4.111593 m | 1466557253, version 1, `highway=service`, `oneway=yes` | 1466557253, version 1, `highway=service`, `oneway=yes` | 0.016 m / 0.044 m |

This establishes that the returned terminal edges reach mapped service roads by the station pins. Private forecourt permissions, pump operation, opening hours, and current fuel prices were outside this check. Road data attribution is Geoapify and © OpenStreetMap contributors.

## Map and returned geometry

The API's returned route geometry exactly equals the raw Geoapify stopover response. Its canonical JSON SHA-256 is `5d1a1ced4c22c5a077bdd1e884d29512f685611ce31345b1844060d1e23a6c25`.

To inspect that exact response without another routing request, the unchanged map UI was temporarily served with the saved authenticated HTTP response on a verification-only local server. The UI showed `LIVE · road_verified`, KWIK STAR #932 and ONE9 #901 markers, 1,013.99 miles, 51.4 gallons purchased, $152.21, and two upstream calls. The expanded response showed the same three legs and fuel quantities listed above. The rendered SVG route had one path with three leg subpaths. Source inspection confirmed that `result.route`, `result.stops`, `result.legs`, and `result.totals` all come from the same response.

The temporary response viewer and capture server were stopped after inspection. The ordinary Django server was restarted on `http://127.0.0.1:8000/` with `.env` loading. This map check added zero routing requests. The existing key-free OSRM demos remain labeled as recorded fixtures.

## Tests and submission audit

```sh
.venv/bin/python manage.py test -v 1
.venv/bin/python manage.py check
.venv/bin/python -m pip check
```

All **37 tests passed** with Geoapify configured. The suite includes dotenv loading and shell precedence, zero purchases, partial starting fuel, exact 500-mile boundaries, multiple purchases, the $110 regression, price conflicts and atomic import, coverage gaps, a detour invalidating a stop, access-road rejection, provider failures, and the request cap. Django and dependency checks passed. Tests use controlled provider responses and send no routing requests.

Before repository creation, a prospective Git file-set audit used a separate temporary bare repository. `.env`, the SQLite database, virtual environment, bytecode, the canonical employer CSV, and raw verification captures are ignored. The real credential, including encoded variants, occurred in zero prospective submission files. The original CSV remains outside the project. Sanitized live response, timing, and road-access evidence contain no key.

Recorded demo fixtures retain prices for eight assessment stations. The new live evidence contains the two selected stations' snapshot prices. These small excerpts support reproducibility while the original CSV and database are excluded. The synthetic regression uses invented prices.

The [four-minute Loom script](loom-script.md) now leads with the authenticated live result. Source is available in the [Spotter Fuel Planner repository](https://github.com/piyushkr0509/spotter-fuel-planner). Recording the Loom and sharing the submission links remain submission steps.

## December 4 stress follow-up

The subsequent [stress pass](stress-test-report.md) fixed numeric precision, malformed-provider and import validation, and catalog concurrency issues. The suite now has 67 passing tests. The authenticated December 3 responses were replayed through the hardened parser and access checks successfully. Stress measurements used saved responses with outbound routing disabled. The prior live timing above remains a December 3 observation.

## December 4 submission-readiness check

A clean-room copy of the 72 Git-eligible files, with networking disabled and no local environment, database, assessment CSV, raw captures, or virtual environment, applied migrations and passed all 67 tests. The Postman demos returned the expected 200, 200, and 422 responses, the map loaded, and local documentation links resolved. The existing interpreter supplied the pinned dependencies.

A fresh authenticated live API request after the stress fixes returned HTTP 200 and `road_verified`, selected KWIK STAR #932 and ONE9 #901, and returned the same $152.21 ledger. It used two upstream routing requests and took 6,246.51 ms in the API and 6,256.296 ms end-to-end. Evidence is in [readiness-live-response.json](evidence/readiness-live-response.json) and [readiness-live-metrics.json](evidence/readiness-live-metrics.json). This is an additional single-request observation. The source repository is linked above. A recorded Loom link remains required for the final submission.
