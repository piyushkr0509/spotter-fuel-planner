import json
import time
from decimal import Decimal

from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from .demo import public_cases
from .service import build_plan


def index(request):
    return render(request, 'fuel/index.html')


@require_GET
def demo_cases(request):
    return JsonResponse({'cases': public_cases()})


@csrf_exempt
def fuel_plans(request):
    # Stateless calculation endpoint. It uses no cookie-authenticated authority
    # and makes no account/database mutations. Postman and curl need no CSRF token.
    started = time.perf_counter()
    if request.method != 'POST':
        response = JsonResponse({'status': 'invalid_request', 'error': 'Use POST.'}, status=405)
        response['Allow'] = 'POST'
        return response
    if request.content_type != 'application/json':
        return JsonResponse({'status': 'invalid_request', 'error': 'Use Content-Type application/json.'}, status=415)
    try:
        payload = json.loads(request.body, parse_float=Decimal)
        result = build_plan(payload)
    except (ValueError, RequestDataTooBig, UnicodeDecodeError, RecursionError) as error:
        return JsonResponse({'status': 'invalid_request', 'error': str(error),
                             'upstream_request_count': getattr(error, 'upstream_request_count', 0)}, status=400)
    result['latency_ms'] = round((time.perf_counter() - started) * 1000, 2)
    status = {'planned': 200, 'no_verified_fuel_plan': 422, 'provider_failure': 503}[result['status']]
    response = JsonResponse(result, status=status)
    response['Cache-Control'] = 'no-store'
    return response
