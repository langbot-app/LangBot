"""Shared helpers for regression profiles and Workspace HTTP requests."""

import copy
import json
import math
import re
import urllib.error
import urllib.request


class ScenarioUnavailable(RuntimeError):
    """An explicit prerequisite is missing; this is not a passed assertion."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def endpoint(suite, path):
    require(path.startswith('/') and not path.startswith('//'), 'Scenario API path must be relative to Core')
    base = suite.connection.get('endpoint')
    require(bool(base), 'Scenario needs the endpoint verified by lbctl whoami')
    return base.rstrip('/') + path


def auth_headers(suite):
    source = suite.connection.get('credential_source', '')
    key = suite.env.get(source.removeprefix('env:')) if source.startswith('env:') else None
    require(bool(key), 'Scenario requires environment-backed lbctl credentials')
    if key not in suite.secrets:
        suite.secrets.append(key)
    return {'Authorization': 'Bearer ' + key, 'X-Workspace-Id': suite.variables['workspace_uuid']}


def api(suite, method, path, body=None, headers=None, *, timeout=90):
    request_headers = dict(auth_headers(suite) if headers is None else headers)
    request_headers.setdefault('X-Workspace-Id', suite.variables['workspace_uuid'])
    if body is not None:
        request_headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(
        endpoint(suite, path),
        method=method,
        headers=request_headers,
        data=json.dumps(body).encode() if body is not None else None,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(request, timeout=suite.timeout(timeout))
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


REFERENCE = re.compile(r'\$\{([a-zA-Z][a-zA-Z0-9_-]*)\}')


def resolve(value, variables):
    if isinstance(value, dict):
        return {key: resolve(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, variables) for item in value]
    if isinstance(value, str):
        return REFERENCE.sub(lambda match: str(variables[match[1]]), value)
    return value


def merge(base, patch):
    result = copy.deepcopy(base)
    for key, value in patch.items():
        result[key] = (
            merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
        )
    return result


def contains_fields(actual, expected):
    """Check submitted fields while allowing server-generated defaults."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and contains_fields(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(contains_fields(left, right) for left, right in zip(actual, expected))
        )
    return actual == expected


def number(value, label, *, minimum=0, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{label} must be a finite number')
    if value < minimum or (integer and not isinstance(value, int)):
        raise ValueError(f'{label} must be {"an integer " if integer else ""}>= {minimum}')


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None
