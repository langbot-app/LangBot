"""Instance-owned policy for the shared Cloud Box Runtime."""

from urllib.parse import urlsplit

from langbot_plugin.box.errors import BoxAdmissionError
from langbot_plugin.box.models import SandboxAdmissionPolicy
from pydantic import ValidationError


def cloud_box_policy(box: dict) -> SandboxAdmissionPolicy | None:
    if box.get('enabled') is False:
        return None
    if box.get('enabled') is not True:
        raise BoxAdmissionError('Cloud runtime requires box.enabled to be an explicit boolean')
    runtime = box.get('runtime')
    endpoint = runtime.get('endpoint') if isinstance(runtime, dict) else None
    try:
        address = urlsplit(endpoint.strip() if isinstance(endpoint, str) else '')
        external = address.scheme in ('ws', 'wss', 'http', 'https') and address.hostname and address.port != 0
    except ValueError:
        external = False
    if not external:
        raise BoxAdmissionError('Cloud runtime requires a shared external box.runtime.endpoint')

    raw = box.get('admission')
    if not isinstance(raw, dict):
        raise BoxAdmissionError('Cloud runtime requires a Box admission policy')
    ttl = raw.get('max_grant_ttl_sec')
    if type(ttl) is not int or not 1 <= ttl <= 300:
        raise BoxAdmissionError('Cloud Box admission max_grant_ttl_sec must be between 1 and 300')
    quota = raw.get('workspace_quota_mb')
    if type(quota) is not int or quota <= 0:
        raise BoxAdmissionError('Cloud Box admission workspace_quota_mb must be a positive integer')
    if (
        raw.get('required') is not True
        or raw.get('logical_session_id') != 'global'
        or raw.get('required_backend') not in ('nsjail', 'e2b', 'opensandbox')
        or raw.get('max_sessions', 16) == 0
        or raw.get('max_managed_processes') != 0
    ):
        raise BoxAdmissionError('Cloud runtime requires grant-enforced Box admission and zero managed processes')
    try:
        policy = SandboxAdmissionPolicy.model_validate(raw)
    except ValidationError as exc:
        raise BoxAdmissionError('Cloud Box sandbox admission policy is invalid') from exc
    if box.get('backend') != policy.required_backend:
        raise BoxAdmissionError(f'Cloud runtime requires box.backend={policy.required_backend}')
    if policy.required_backend == 'opensandbox' and (
        policy.read_only_rootfs or (box.get('opensandbox') or {}).get('allow_writable_rootfs') is not True
    ):
        raise BoxAdmissionError('Managed OpenSandbox requires explicit writable rootfs approval')
    return policy
