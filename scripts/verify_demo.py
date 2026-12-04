"""Exercise the public API through Django without any key or network calls."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django

django.setup()
from django.test import Client

client = Client()
for demo, start, finish, expected_status in [
    ('chicago-denver', 'Chicago, IL', 'Denver, CO', 200),
    ('regression', 'Chicago, IL', 'Denver, CO', 200),
    ('gap', 'Los Angeles, CA', 'Seattle, WA', 422),
]:
    response = client.post('/api/v1/fuel-plans', {'start': start, 'finish': finish, 'demo': demo},
                           content_type='application/json')
    result = response.json()
    assert response.status_code == expected_status, result
    assert result['upstream_request_count'] == 0, result
    assert result['data_mode'] == 'fixture', result
    print(json.dumps({'demo': demo, 'http_status': response.status_code,
                      'status': result['status'], 'totals': result['totals'],
                      'upstream_request_count': result['upstream_request_count'],
                      'latency_ms': result['latency_ms']}))
