"""Explicit recorded/synthetic scenarios for a reproducible, key-free demo."""

import json
from pathlib import Path

from .routing import ProviderFailure, Route

FIXTURES = Path(__file__).resolve().parent.parent / 'data' / 'fixtures'


def load_case(name):
    if name not in {'chicago-denver', 'regression', 'gap'}:
        raise ValueError('Unknown demo. Choose chicago-denver, regression, or gap.')
    return json.loads((FIXTURES / f'{name}.json').read_text())


class FixtureRouter:
    calls = 0

    def __init__(self, case):
        self.case = case
        self.replays = 0

    def route(self, points):
        self.replays += 1
        if self.replays > 3:
            raise ProviderFailure('call_budget_exhausted', 0)
        for record in self.case['routes']:
            expected = record['points']
            if len(expected) == len(points) and all(
                abs(a - b) < 0.00001
                for pair, other in zip(expected, points) for a, b in zip(pair, other)
            ):
                return Route(**record['route'])
        raise ProviderFailure('fixture_itinerary_unavailable', 0)


def public_cases():
    return [{key: case[key] for key in ('id', 'title', 'start', 'finish', 'description')}
            for case in map(load_case, ('chicago-denver', 'regression', 'gap'))]
