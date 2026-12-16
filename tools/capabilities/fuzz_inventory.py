"""Discover HTTP routes eligible for input contract probes."""

import re

from tools.capabilities.coverage import route_inventory


# Skip destructive lifecycle/auth mutations, websockets/SSE streams, and routes
# that make outbound public-internet requests during an offline blackbox run.
ROUTE_MATRIX_SKIP_SUBSTRINGS = (
    '/ws',
    '/stream',
    '/shutdown',
    '/restart',
    '/reset',
    '/setup',
    '/user/init',
    '/user/auth',
    '/user/password',
    '/user/change-password',
    '/user/set-password',
    '/user/logout',
    '/logout',
    '/user/passkey',
    '/user/space',
    '/user/bind-space',
    '/space-share/',
    '/lark/create-app',
    '/github/',
    '/marketplace',
    '/plugins/install/github',
    '/skills/install/github',
    '/webhooks/',
    '/plugin-webhooks/',
)
# These operations ignore the input body and probe the configured provider.
OUTBOUND_CONNECTION_TESTS = {
    ('POST', '/api/v1/workspaces/current/services/search/test'),
    ('POST', '/api/v1/workspaces/current/services/render/test'),
}
PATH_PARAM_RE = re.compile(r'<[^>]+>')


def discover_matrix_routes(root=None):
    """Discover RouterGroup HTTP routes eligible for automated negative-input probing."""
    inventory = route_inventory({'contracts': []}, root=root)
    groups = 'src/langbot/pkg/api/http/controller/groups/'
    discovered = []
    seen = set()
    for entry in inventory['routes']:
        if not entry['source'].startswith(groups):
            continue
        method, template = entry['route'].split(' ', 1)
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
            continue
        if any(token in template for token in ROUTE_MATRIX_SKIP_SUBSTRINGS):
            continue
        if (method, template) in OUTBOUND_CONNECTION_TESTS or (method, template) in seen:
            continue
        seen.add((method, template))
        discovered.append((method, template))
    discovered.sort(key=lambda item: (item[1], item[0]))
    return discovered


def materialize_probe_path(template):
    def replace(match):
        token = match.group(0)
        return '99999999' if token.startswith('<int:') else 'nonexistent-fuzz-id-123'

    return PATH_PARAM_RE.sub(replace, template)
