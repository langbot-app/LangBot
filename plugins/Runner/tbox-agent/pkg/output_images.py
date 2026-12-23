"""Return image answers identified by the current Tbox chat stream."""

from __future__ import annotations

import httpx

from pkg.tbox_client import TboxAPIError


class TboxImages:
    def __init__(self, outputs):
        self.outputs = outputs
        self.lanes = set()
        self.message_id = ""
        self.conversation_id = ""
        self.ambiguous = False

    def observe(self, chunk):
        kind = chunk.get("type")
        lane = chunk.get("lane") or "default"
        payload = chunk.get("payload")
        if kind == "revoke":
            self.lanes.discard(lane)
        if not isinstance(payload, dict):
            return
        if kind == "header" and payload.get("mediaType") == "image":
            if len(self.lanes) >= 100:
                raise TboxAPIError("Too many Tbox image lanes", code="tbox.output_limit")
            self.lanes.add(lane)
        if kind in ("header", "chunk"):
            for name, key in (("message_id", "messageId"), ("conversation_id", "conversationId")):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    current = getattr(self, name)
                    if current and current != value:
                        self.ambiguous = True
                    setattr(self, name, value)

    async def register(self, client, app_id, extra_hosts):
        from langbot_plugin.api.agent_tools.remote_outputs import read_output_bytes

        if self.ambiguous or not self.message_id or not self.conversation_id:
            raise TboxAPIError("Cannot identify the current Tbox image reply", code="tbox.output_unavailable")
        urls = await client.image_answers(app_id, self.conversation_id, self.message_id, sorted(self.lanes))
        if not urls:
            raise TboxAPIError("Current Tbox image answer is unavailable", code="tbox.output_unavailable")
        hosts = {"api.tbox.cn", *(h.strip().lower() for h in extra_hosts.split(",") if h.strip())}
        types = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=client.timeout) as http:
            for index, url in enumerate(urls, 1):
                try:
                    target = httpx.URL(url)
                    if (
                        target.scheme != "https"
                        or target.host not in hosts
                        or target.port not in (None, 443)
                        or target.userinfo
                        or target.fragment
                    ):
                        raise ValueError
                    async with http.stream("GET", target, headers={"Accept-Encoding": "identity"}) as response:
                        mime_type = response.headers.get("content-type", "").split(";")[0].lower().strip()
                        if (
                            mime_type not in types
                            or response.headers.get("content-encoding", "identity").lower() != "identity"
                        ):
                            raise ValueError
                        raw = await read_output_bytes(response)
                    if not raw:
                        raise ValueError
                    await self.outputs.add(
                        f"tbox-image-{index}.{types[mime_type]}",
                        raw,
                        mime_type=mime_type,
                        source_id=f"tbox:{self.conversation_id}:{self.message_id}:{index}",
                    )
                except Exception:
                    # Provider URLs can contain signed credentials. Do not expose them in run errors.
                    raise TboxAPIError(
                        "Could not return the current Tbox image", code="tbox.output_unavailable"
                    ) from None
