"""Regenerate the $110 model fixture. These distances and stations are invented."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fuel.locations import resolve_location

DATA = Path(__file__).resolve().parent.parent / 'data' / 'fixtures'


def route(lines, miles, steps=None):
    return {'distance_miles': sum(miles), 'geometry': {'type': 'MultiLineString', 'coordinates': lines},
            'leg_miles': miles, 'source': 'synthetic_model_fixture', 'step_miles': steps,
            'leg_endpoint_classes': [['service', 'service'] for _ in lines]}


start, finish = resolve_location('Chicago, IL').point, resolve_location('Denver, CO').point
points = [[start[0] + (finish[0] - start[0]) * f, start[1] + (finish[1] - start[1]) * f] for f in [0, .4, .55, 1]]
base = route([points], [1000], [[(0, 1, 400), (1, 2, 150), (2, 3, 450)]])
actual = route([[a, b] for a, b in zip(points, points[1:])], [400, 150, 450])
stations = []
for name, price, point in [('A', 4, points[1]), ('B', 2, points[2])]:
    stations.append({'opis_id': name, 'name': f'Synthetic station {name}', 'latitude': point[1], 'longitude': point[0],
                     'price': price, 'coordinate_source': 'synthetic_fixture', 'source_id': name, 'price_conflict': False})
case = {'id': 'regression', 'title': '$110 fuel optimization regression', 'start': 'Chicago, IL', 'finish': 'Denver, CO',
        'description': 'Synthetic 1,000-mile model. Invented stations A and B at mile 400 and 550. Starting full buys 5 and 45 gallons for $110.',
        'provenance': 'Synthetic geometry, distances, local road classes, station IDs, and prices. Exercises optimization only. No real road-access verification.',
        'stations': stations, 'routes': [{'points': [start, finish], 'route': base}, {'points': points, 'route': actual}]}
(DATA / 'regression.json').write_text(json.dumps(case, indent=2) + '\n')
