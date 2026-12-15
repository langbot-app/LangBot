"""How workflow steps reach LangBot: every capability goes through the Execution API.

The API layer binds ``runtime.api`` to a run; steps never hold the managers behind it.
"""


async def invoke(ap, runtime, action, payload=None, *, message=None) -> dict:
    api = getattr(runtime, 'api', None)
    if api is None:
        raise RuntimeError('This workflow run is not bound to the Execution API')
    return await api(action, payload or {}, message or {})


def workspace_operations(graph) -> frozenset[str]:
    """Workspace operations a definition uses: by its own steps, or by the Agents inside it."""
    used = set()
    for node in (graph or {}).get('nodes') or []:
        config = node.get('config') if isinstance(node, dict) else None
        if not isinstance(config, dict):
            continue
        if node.get('type') == 'convert':
            used.add('render.html' if config.get('mode') == 'html' else 'render.text')
        elif node.get('type') == 'operation':
            name = config.get('operation')
            if isinstance(name, str) and name and not name.startswith('execution.'):
                used.add(name)
        elif node.get('type') == 'agent' and isinstance(config.get('agent'), dict):
            granted = config['agent'].get('allowed_workspace_operations')
            if isinstance(granted, list):
                used.update(item for item in granted if isinstance(item, str))
    return frozenset(used)
