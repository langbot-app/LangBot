"""Observed WebUI navigation and HTTP responses, separate from asserted contracts."""

from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re

from .coverage import http_route_patterns, load_catalog, route_inventory


@lru_cache(maxsize=1)
def browser_inventory():
    router = Path(__file__).resolve().parents[2] / 'web/src/router.tsx'
    pages = sorted(set(re.findall(r"""^\s*path:\s*['"](/[^'"]*)['"]""", router.read_text(), re.M)) - {'/'})
    inventory = route_inventory(load_catalog())
    patterns, unsupported = http_route_patterns(inventory)
    return {
        'pages': pages,
        'http': [
            {'method': method, 'pattern': pattern.pattern, 'route': route}
            for _, method, pattern, route in patterns
            if route.split(' ', 1)[1].startswith('/api/v1/')
        ],
        'unresolved': inventory['unresolved'],
        'unsupported': unsupported,
    }


def require_browser_titles(actual, expected):
    """Validate before exporting any names, including on failed runs."""
    if not expected or len(set(expected)) != len(expected) or sorted(actual) != sorted(expected):
        raise ValueError('Browser titles do not match the feature manifest')


def checked_observation(row, inventory):
    """Reject missing events and any raw path or URL before exporting a receipt."""
    pages, http, unmatched = row.get('pages'), row.get('http'), row.get('unmatched')
    if not isinstance(pages, list) or not pages or not set(pages) <= set(inventory['pages']):
        raise ValueError('Expected navigation to a declared WebUI page')
    routes = {entry['route'] for entry in inventory['http']}
    if not isinstance(http, dict) or not http or not http.keys() <= routes:
        raise ValueError('Expected a declared HTTP route template')
    for codes in http.values():
        if not isinstance(codes, list) or not codes or any(type(c) is not int or not 100 <= c <= 599 for c in codes):
            raise ValueError('Invalid browser response status')
    if type(unmatched) is not int or unmatched < 0:
        raise ValueError('Missing count of unmatched responses')
    return {'pages': pages, 'http': http, 'unmatched': unmatched}


def summarize_browser(directory, required, inventory):
    """Index the checked test titles by visited page and HTTP response status."""
    pages = {page: [] for page in inventory['pages']}
    methods = {rule['route']: defaultdict(list) for rule in inventory['http']}
    unmatched = 0
    for feature, titles in required.items():
        receipt = json.loads((directory / f'{feature}.json').read_text())
        cases = receipt['cases']
        require_browser_titles((c['name'] for c in cases), titles)
        if receipt['passed'] is not True:
            raise ValueError(f'Incomplete feature: {feature}')
        for case in cases:
            if case['status'] != 'passed':
                raise ValueError(f'Unsuccessful browser case in {feature}')
            row = checked_observation(case, inventory)
            ref = feature + '/' + case['name']
            for page in set(row['pages']):
                pages[page].append(ref)
            for method, statuses in row['http'].items():
                for status in set(statuses):
                    methods[method][status].append(ref)
            unmatched += row['unmatched']
    totals = {
        'cases': sum(len(titles) for titles in required.values()),
        'visited_pages': sum(map(bool, pages.values())),
        'pages': len(pages),
        'observed_routes': sum(map(bool, methods.values())),
        'routes_with_2xx': sum(any(200 <= status < 300 for status in codes) for codes in methods.values()),
        'routes': len(methods),
        'unmatched_responses': unmatched,
    }
    return {
        'version': 1,
        'scope': 'Main-frame visits and browser HTTP responses only. Background reads count. '
        'API fixtures, WebSockets and dynamic routes are excluded. Hits do not prove behavior contracts.',
        'totals': totals,
        'unvisited_pages': sorted(path for path, refs in pages.items() if not refs),
        'unobserved_routes': sorted(route for route, codes in methods.items() if not codes),
        'non_2xx_only': sorted(
            route for route, codes in methods.items() if codes and not any(200 <= status < 300 for status in codes)
        ),
        'pages': pages,
        'http': methods,
        'unresolved_declarations': inventory['unresolved'],
        'unsupported_templates': inventory['unsupported'],
    }


def render_browser(report):
    t = report['totals']
    missing = ', '.join(f'`{page}`' for page in report['unvisited_pages']) or 'none'
    return (
        f'### WebUI observations across {t["cases"]} cases\n\n{report["scope"]}\n\n'
        f'- Pages visited {t["visited_pages"]}/{t["pages"]}\n'
        f'- Unvisited pages — {missing}\n'
        f'- API methods observed {t["observed_routes"]}/{t["routes"]} '
        f'({t["routes_with_2xx"]} with a 2xx response)\n'
        f'- Unmatched API responses {t["unmatched_responses"]}\n'
    )
