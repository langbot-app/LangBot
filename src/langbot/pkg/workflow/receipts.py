"""Shared workflow result projection for scheduled and interactive calls."""

from langbot_plugin.api.entities.builtin.platform.message import Plain

SECRET_MASK = '***'


def secret_settings(graph):
    return {
        item['key']: str(item['value'])
        for item in (graph or {}).get('settings') or []
        if isinstance(item, dict) and item.get('type') == 'secret' and item.get('key') and item.get('value')
    }


def plain_text(chain):
    return ''.join(part.text for part in chain if isinstance(part, Plain))


def hide(value, secrets):
    """Records never hold what a secret setting says."""
    if not secrets:
        return value
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, SECRET_MASK)
        return value
    if isinstance(value, dict):
        return {key: hide(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [hide(item, secrets) for item in value]
    return value


class WorkflowExecutionFailedError(Exception):
    """Raised when a workflow execution finishes with failed status."""

    def __init__(self, execution_id: str, message: str) -> None:
        super().__init__(message)
        self.execution_id = execution_id
        self.message = message
