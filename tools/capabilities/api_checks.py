"""HTTP and ownership checks shared by the local API contract cases."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import re
import urllib.error
import urllib.request
from uuid import uuid4

from tools.base.evidence import checked, declare_expected_log_anomaly
from tools.base.common import api, auth_headers, endpoint, require
from tools.base.cleanup import cleanup, journal


def check(row, name, condition, message):
    return checked(row, name, lambda: require(condition, message))


def request(suite, row, method, path, body=None, *, expected=200, headers=None, check_name=None):
    step = {'method': method, 'path': path, 'expected_status': expected}
    if check_name is not None:
        step['check'] = check_name
    row.setdefault('http_steps', []).append(step)
    status, response = api(suite, method, path, body, headers=headers)
    step['status'] = status
    check(
        row,
        check_name or f'http_{len(row["http_steps"])}',
        status == expected
        and isinstance(response, dict)
        and ((response.get('code') == 0) if expected < 400 else (response.get('code') not in (None, 0))),
        f'{method} {path}: expected HTTP {expected} with matching business status, got {status}',
    )
    return response.get('data', {}) if expected < 400 else response


def raw_request(suite, method, path, *, headers=None, data=None):
    request_headers = dict(auth_headers(suite) if headers is None else headers)
    request = urllib.request.Request(
        endpoint(suite, path),
        method=method,
        headers=request_headers,
        data=data,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(request, timeout=suite.timeout(90))
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        response_headers = {key.lower(): value for key, value in response.headers.items()}
        return response.status, response_headers, response.read()


def expected_access(suite, row, method, path, status, started, reason):
    """Match one access-log entry for a specific intentional HTTP rejection."""
    path = re.sub(r'(?<=/)[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?=/|$)', '#', path.partition('?')[0])
    declare_expected_log_anomaly(
        suite,
        row,
        pattern=f'core|CORE.HTTP|access||{method} {path} {status}',
        max_count=1,
        case=row['case'],
        reason=reason,
        not_before=started,
        not_after=datetime.now(timezone.utc) + timedelta(seconds=1),
    )


def rejection_probe(suite, row, expected, transport, method, path, *args, **kwargs):
    """Record only the anticipated status, leaving response and business checks with the caller."""
    started = datetime.now(timezone.utc)
    response = transport(suite, method, path, *args, **kwargs)
    if response[0] == expected:
        expected_access(
            suite, row, method, path, expected, started, 'Verify the expected rejection or deleted resource.'
        )
    return response


def unique_name():
    return 'qa-api-' + uuid4().hex


def user_headers(suite):
    token = suite.env.get('LANGBOT_QA_USER_TOKEN')
    require(bool(token), 'API contracts require the disposable test account token')
    if token not in suite.secrets:
        suite.secrets.append(token)
    return {'Authorization': 'Bearer ' + token}


@contextmanager
def tracked_resource(suite, row, collection, name, *, item_key, list_key, record_absence=False):
    """Clean an owned UUID resource even if its creation unexpectedly succeeds or times out."""
    owned = {'kind': item_key, 'name': name, 'state': 'creating'}
    row.setdefault('owned_resources', []).append(owned)
    journal(suite, row)

    def remove():
        if 'uuid' not in owned:
            items = request(suite, row, 'GET', collection)[list_key]
            matches = [item for item in items if item.get('name') in (name, name + '-updated')]
            require(len(matches) <= 1, 'Ambiguous owned resource identity')
            if not matches:
                owned['state'] = 'absent'
                return
            owned['uuid'] = matches[0]['uuid']
        path = collection + '/' + owned['uuid']
        status, response = api(suite, 'GET', path)
        if status != 404:
            require(status == 200 and response.get('code') == 0, 'Cannot read resource before cleanup')
            item = response['data'][item_key]
            require(
                item.get('uuid') == owned['uuid'] and item.get('name') in (name, name + '-updated'),
                'Resource ownership changed before cleanup',
            )
            request(suite, row, 'DELETE', path)
        started = datetime.now(timezone.utc)
        request(suite, row, 'GET', path, expected=404)
        if record_absence:
            expected_access(
                suite, row, 'GET', collection + '/#', 404, started, 'Verify the owned resource was deleted.'
            )
        owned['state'] = 'deleted'

    try:
        yield owned
    finally:
        cleanup(suite, row, 'cleanup_' + item_key + '_' + name, remove)


@contextmanager
def owned_resource(suite, row, collection, body, *, item_key, list_key, record_absence=False):
    with tracked_resource(
        suite, row, collection, body['name'], item_key=item_key, list_key=list_key, record_absence=record_absence
    ) as owned:
        result = request(suite, row, 'POST', collection, body)
        owned.update(uuid=result['uuid'], state='created')
        journal(suite, row)
        yield collection + '/' + owned['uuid'], owned['uuid']
