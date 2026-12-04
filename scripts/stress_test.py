"""Reproduce local API stress without consuming routing-provider quota.

The optional capture directory exercises the full imported catalog against saved
Geoapify responses. HTTP load runs on an ephemeral local port with outbound
routing disabled. This measures local processing, serialization and concurrency.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import random
from socketserver import ThreadingMixIn
import statistics
import sys
from threading import Thread
from time import perf_counter
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
os.environ['DJANGO_DEBUG'] = '0'
import django

django.setup()
from django.core.wsgi import get_wsgi_application
from django.test import Client
from fuel.routing import ProviderFailure, _geoapify_route


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 128


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


def summary(samples):
    ordered = sorted(samples)
    return {'samples': len(samples), 'median_ms': round(statistics.median(samples), 3),
            'p95_ms': round(ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)], 3),
            'max_ms': round(ordered[-1], 3)}


def input_fuzz(count):
    rng = random.Random(4577)
    values = [None, False, True, 0, 50, -1, 51, 1e308, float('nan'), float('inf'),
              '', 'Chicago, IL', 'Denver, CO', [], {}, ['gap'],
              {'latitude': 41.88, 'longitude': -87.63},
              {'latitude': 10**500, 'longitude': 0}, {'latitude': 0, 'longitude': 0}]
    cases = [json.dumps({field: rng.choice(values) for field in rng.sample(
        ['start', 'finish', 'starting_fuel_gallons', 'demo', 'unknown'], rng.randrange(6))}).encode()
        for _ in range(count)]
    cases += [b'', b'null', b'[]', b'1', b'"a"', b'\xff', b'[' * 1500 + b']' * 1500,
              b'{"start":' + b'1' * 5000 + b'}', b'{"padding":"' + b'x' * 20000 + b'"}']
    statuses = Counter()
    client = Client()
    started = perf_counter()
    with patch('fuel.service.get_router', side_effect=ProviderFailure('stress_provider_disabled', 0)):
        for body in cases:
            response = client.post('/api/v1/fuel-plans', body, content_type='application/json')
            assert response.status_code in {400, 415, 422, 503}, response.status_code
            statuses[response.status_code] += 1
    return {'cases': len(cases), 'unhandled_errors': 0, 'statuses': dict(statuses),
            'elapsed_seconds': round(perf_counter() - started, 3)}


def recorded_router(capture_dir):
    records = [json.loads(path.read_text()) for path in sorted(capture_dir.glob('provider-*.json'))]
    if len(records) != 2 or any(record['http_status'] != 200 for record in records):
        raise ValueError('Capture directory requires two successful Geoapify responses.')
    parsed = []
    for record in records:
        points = [tuple(reversed(tuple(map(float, point.split(',')))))
                  for point in record['query']['waypoints'][0].split('|')]
        parsed.append((points, record['payload']))

    class RecordedRouter:
        def __init__(self):
            self.calls = 0

        def route(self, points):
            self.calls += 1
            if self.calls > 3:
                raise ProviderFailure('call_budget_exhausted', self.calls)
            for expected, payload in parsed:
                if len(expected) == len(points) and all(
                    abs(a - b) < 0.000001 for pair, other in zip(points, expected)
                    for a, b in zip(pair, other)
                ):
                    return _geoapify_route(payload, len(points) - 1)
            raise ProviderFailure('stress_capture_mismatch', self.calls)

    return RecordedRouter


def http_load(requests, workers, capture_dir):
    payloads = [
        ('chicago-denver', {'start': 'Chicago, IL', 'finish': 'Denver, CO', 'demo': 'chicago-denver'}, 200),
        ('regression', {'start': 'Chicago, IL', 'finish': 'Denver, CO', 'demo': 'regression'}, 200),
        ('gap', {'start': 'Los Angeles, CA', 'finish': 'Seattle, WA', 'demo': 'gap'}, 422),
    ]
    with ExitStack() as stack:
        network = stack.enter_context(patch('fuel.routing.urlopen', side_effect=AssertionError('Outbound routing disabled')))
        if capture_dir:
            stack.enter_context(patch('fuel.service.get_router', side_effect=recorded_router(capture_dir)))
            payloads.append(('catalog-recorded-provider', {'start': 'Chicago, IL', 'finish': 'Denver, CO'}, 200))
        server = make_server('127.0.0.1', 0, get_wsgi_application(), server_class=ThreadedServer,
                             handler_class=QuietHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}/api/v1/fuel-plans'

        def send(job):
            name, payload, expected = job
            request = Request(url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
            started = perf_counter()
            try:
                response = urlopen(request, timeout=60)
            except HTTPError as error:
                response = error
            with response:
                code = response.code
                result = json.load(response)
            elapsed = (perf_counter() - started) * 1000
            assert code == expected, (name, code, result.get('reason'))
            if expected == 200:
                assert result['status'] == 'planned'
                assert all(leg['arrival_gallons'] >= 0 for leg in result['legs'])
                totals = result['totals']
                balance = result['starting_fuel_gallons'] + totals['gallons_purchased'] - totals['gallons_consumed']
                assert abs(balance - totals['arrival_gallons']) < 0.000003
                expected_cost = {'chicago-denver': 182.53, 'regression': 110, 'catalog-recorded-provider': 152.21}
                assert totals['estimated_spend'] == expected_cost[name]
            expected_calls = 2 if name == 'catalog-recorded-provider' else 0
            assert result['upstream_request_count'] == expected_calls
            return name, elapsed, code

        try:
            cold = {job[0]: round(send(job)[1], 3) for job in payloads}
            jobs = [payloads[index % len(payloads)] for index in range(requests)]
            started = perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(send, jobs))
            seconds = perf_counter() - started
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert network.call_count == 0
    groups = defaultdict(list)
    for name, elapsed, _ in results:
        groups[name].append(elapsed)
    return {'requests': requests, 'workers': workers, 'errors': 0,
            'outbound_routing_http_requests': network.call_count,
            'elapsed_seconds': round(seconds, 3), 'requests_per_second': round(requests / seconds, 2),
            'cold_request_ms': cold, 'overall': summary([r[1] for r in results]),
            'workloads': {name: summary(samples) for name, samples in groups.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--requests', type=int, default=400)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--fuzz-cases', type=int, default=4000)
    parser.add_argument('--capture-dir', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if min(args.requests, args.workers) <= 0 or args.fuzz_cases < 0:
        parser.error('Requests and workers must be positive; fuzz cases must be nonnegative.')
    result = {'scope': 'Local recorded-response stress; external routing disabled.',
              'input_fuzz': input_fuzz(args.fuzz_cases),
              'http_load': http_load(args.requests, args.workers, args.capture_dir)}
    rendered = json.dumps(result, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + '\n')
    print(rendered)


if __name__ == '__main__':
    main()
