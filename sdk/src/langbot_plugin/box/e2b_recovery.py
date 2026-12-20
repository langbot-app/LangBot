"""E2B control-plane calls for disposable managed sandboxes."""

from __future__ import annotations

import httpx

from .errors import BoxError

MANAGED_OWNER = "langbot-managed-owner"


class E2BCreateRejected(BoxError):
    """The provider refused the request before allocating a sandbox."""


class E2BCreateBusy(E2BCreateRejected):
    """Creation can safely be attempted again."""


class E2BCreateUnconfirmed(BoxError):
    owner: str


async def managed_sandbox_states(
    connection: dict[str, str],
    owner: str,
    *,
    include_pausing: bool = False,
    expected_id: str | None = None,
) -> dict[str, str | None]:
    # CubeSandbox can omit fields required by the SDK's SandboxInfo model.
    # Read only ownership, ID and state, never connect to a paused guest.
    headers = {"X-API-Key": connection["api_key"]}
    params = {
        "metadata": f"{MANAGED_OWNER}={owner}",
        "state": "running,paused,pausing" if include_pausing else "running,paused",
        "limit": "100",
    }
    matches = {}
    async with httpx.AsyncClient(
        base_url=connection["api_url"], headers=headers, timeout=10
    ) as client:
        while True:
            reply = await client.get("v2/sandboxes", params=params)
            # CubeSandbox folds pausing into paused unless explicitly requested.
            # E2B itself understands only running and paused.
            if (
                include_pausing
                and reply.status_code in (400, 422)
                and "nextToken" not in params
            ):
                include_pausing = False
                params["state"] = "running,paused"
                continue
            reply.raise_for_status()
            rows = reply.json()
            if not isinstance(rows, list):
                raise BoxError("Invalid E2B sandbox listing")
            for item in rows:
                if (item.get("metadata") or {}).get(MANAGED_OWNER) != owner:
                    if expected_id and item.get("sandboxID") == expected_id:
                        raise BoxError("E2B sandbox owner changed")
                    continue
                sandbox_id = item["sandboxID"]
                if not isinstance(sandbox_id, str) or not sandbox_id:
                    raise BoxError("Invalid E2B sandbox ID")
                if sandbox_id in matches and matches[sandbox_id] != item.get("state"):
                    raise BoxError("Inconsistent E2B sandbox state")
                matches[sandbox_id] = item.get("state")
            token = reply.headers.get("x-next-token")
            if not token:
                break
            params["nextToken"] = token

    return matches


async def kill_confirmed(sandbox, sandbox_id: str, **options) -> bool:
    """A DELETE 404 can also mean that the provider disables this route."""
    from e2b import SandboxNotFoundException

    try:
        deleted = await sandbox.kill(sandbox_id=sandbox_id, **options)
    except SandboxNotFoundException:
        deleted = False
    if deleted is not False:
        return True
    try:
        await sandbox.get_info(sandbox_id=sandbox_id, **options)
    except SandboxNotFoundException:
        return True
    return False


async def owned_ids(record, *, remove: bool = False) -> set[str]:
    matches = set(await managed_sandbox_states(record.connection, record.owner))
    if not remove:
        return matches
    from e2b import AsyncSandbox

    if record.sandbox not in matches:
        if matches:
            raise BoxError("E2B ownership marker belongs to a different sandbox")
        # A list miss alone cannot confirm a delete whose reply was lost.
        from e2b import SandboxNotFoundException

        try:
            info = await AsyncSandbox.get_info(
                sandbox_id=record.sandbox,
                request_timeout=10,
                debug=False,
                **record.connection,
            )
        except SandboxNotFoundException:
            return set()
        if (
            info.sandbox_id != record.sandbox
            or (info.metadata or {}).get(MANAGED_OWNER) != record.owner
        ):
            raise BoxError("E2B sandbox ownership could not be verified")
    deleted = await kill_confirmed(
        AsyncSandbox,
        record.sandbox,
        request_timeout=10,
        debug=False,
        **record.connection,
    )
    if deleted is False or record.sandbox in await managed_sandbox_states(
        record.connection, record.owner
    ):
        raise BoxError("E2B deletion has not been confirmed")
    return set()
