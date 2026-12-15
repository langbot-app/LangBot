"""Managed OpenSandbox allocation checks and restart cleanup."""

from __future__ import annotations

import asyncio
import hashlib

from .errors import BoxError, BoxValidationError

OWNER = "langbot-managed-owner"


def connection_id(connection, image: str) -> str:
    """Match a signed Space account without accepting a connection over RPC."""
    origin = f"{connection.protocol}://{connection.domain}"
    return hashlib.sha256(
        "\0".join(("opensandbox", origin, image, connection.api_key)).encode()
    ).hexdigest()


async def confirm(sandbox, owner: str, image: str, cpus: float, memory_mb: int) -> bool:
    try:
        info = await asyncio.wait_for(sandbox.get_info(), timeout=10)
        if info.id != sandbox.id or (info.metadata or {}).get(OWNER) != owner:
            raise BoxValidationError("OpenSandbox allocation ownership mismatch")
        if info.status.state != "Running":
            return False
        if not info.image or info.image.image != image:
            raise BoxValidationError("OpenSandbox allocation image mismatch")
        metrics = await asyncio.wait_for(sandbox.get_metrics(), timeout=10)
        if metrics.cpu_count != cpus or metrics.memory_total_in_mib != memory_mb:
            raise BoxValidationError("OpenSandbox allocation size mismatch")
        return True
    except BoxError:
        raise
    except Exception as exc:
        if getattr(exc, "status_code", None) == 404:
            return False
        raise BoxError("Cannot verify OpenSandbox allocation") from None


async def owned_ids(record, *, remove: bool = False) -> set[str]:
    """Resolve the sealed attempt. A missing list entry alone never proves deletion."""
    from opensandbox import SandboxManager
    from opensandbox.config import ConnectionConfig
    from opensandbox.models import SandboxFilter

    config = ConnectionConfig(
        **record.connection, disable_metrics=True, follow_redirects=False
    )
    async with await SandboxManager.create(connection_config=config) as manager:
        sid = record.sandbox
        if not sid:
            found = (
                await manager.list_sandbox_infos(
                    SandboxFilter(metadata={OWNER: record.owner}, page_size=2)
                )
            ).sandbox_infos
            if not found:
                return set()
            if len(found) != 1:
                raise BoxError("Ambiguous OpenSandbox creation receipt")
            sid = found[0].id
        try:
            info = await manager.get_sandbox_info(sid)
            if info.id != sid or (info.metadata or {}).get(OWNER) != record.owner:
                raise BoxError("OpenSandbox cleanup ownership mismatch")
            if remove:
                await manager.kill_sandbox(sid)
                await manager.get_sandbox_info(sid)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            return set()
        return {sid}
