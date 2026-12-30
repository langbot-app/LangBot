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


async def _read_lines(sandbox, *paths: str, limit: int = 1) -> list[str]:
    # Kernel pseudo-files can report a size of zero. Ask execd for lines,
    # not a byte range. Drain all siblings before falling back to metrics.
    values = await asyncio.gather(
        *(sandbox.files.read_file(path, offset=1, limit=limit) for path in paths),
        return_exceptions=True,
    )
    lines: list[str] = []
    for value in values:
        if isinstance(value, BaseException):
            raise value
        if not isinstance(value, str):
            raise ValueError("Expected text from OpenSandbox file API")
        lines.append(value)
    return lines


async def _allocation_limits(sandbox) -> tuple[int, int, int] | None:
    """Read quota, period and bytes only from execd's own read-only cgroup."""
    groups, mounts = await _read_lines(
        sandbox, "/proc/self/cgroup", "/proc/self/mountinfo", limit=256
    )
    roots = {}
    for line in groups.splitlines():
        _, controllers, root = line.split(":", 2)
        roots[controllers] = root

    # A visible parent cgroup isn't proof of the sandbox's allocation.
    # Only use known kernel mounts rooted at the process's exact group.
    mounted = set()
    for line in mounts.splitlines():
        fields, _, fs = line.partition(" - ")
        root, path, options = fields.split()[3:6]
        if "ro" in options.split(","):
            mounted.add((fs.split()[0], path, root))

    base = "/sys/fs/cgroup"
    if ("cgroup2", base, roots.get("")) in mounted:
        cpu, memory = await _read_lines(
            sandbox, f"{base}/cpu.max", f"{base}/memory.max"
        )
        quota, period = cpu.split()
    else:
        mem = f"{base}/memory"
        if ("cgroup", mem, roots.get("memory")) not in mounted:
            return None
        for controller in ("cpu,cpuacct", "cpu", "cpuacct,cpu"):
            cpu = f"{base}/{controller}"
            if ("cgroup", cpu, roots.get(controller)) in mounted:
                break
        else:
            return None
        quota, period, memory = await _read_lines(
            sandbox,
            f"{cpu}/cpu.cfs_quota_us",
            f"{cpu}/cpu.cfs_period_us",
            f"{mem}/memory.limit_in_bytes",
        )

    quota_us, period_us, size = int(quota), int(period), int(memory)
    # Unbounded v1 memory is a page-aligned LONG_MAX. v2 uses "max".
    if quota_us <= 0 or period_us <= 0 or not 0 < size < 1 << 60:
        return None
    return quota_us, period_us, size


async def _matches_size(sandbox, cpus: float, memory_mb: int) -> bool:
    # Some execd versions spend one second sampling CPU utilization on
    # get_metrics(). Limits need no sampling. Never cache them across turns.
    try:
        limits = await asyncio.wait_for(_allocation_limits(sandbox), timeout=0.5)
    except Exception:
        limits = None
    if limits is not None:
        quota, period, size = limits
        return quota == cpus * period and size == memory_mb * 1024**2
    metrics = await sandbox.get_metrics()
    return metrics.cpu_count == cpus and metrics.memory_total_in_mib == memory_mb


async def confirm(sandbox, owner: str, image: str, cpus: float, memory_mb: int) -> bool:
    try:
        info = await asyncio.wait_for(sandbox.get_info(), timeout=10)
        if info.id != sandbox.id or (info.metadata or {}).get(OWNER) != owner:
            raise BoxValidationError("OpenSandbox allocation ownership mismatch")
        if info.status.state != "Running":
            return False
        if not info.image or info.image.image != image:
            raise BoxValidationError("OpenSandbox allocation image mismatch")
        if not await asyncio.wait_for(
            _matches_size(sandbox, cpus, memory_mb), timeout=10
        ):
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
