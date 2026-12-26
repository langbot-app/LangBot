"""Materialize trusted dashboard documents only in outgoing legacy payloads."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain

if TYPE_CHECKING:
    from ..agent.runner.dashboard_inputs import DashboardUpload


class DashboardMedia:
    """Share encoded bytes across the two message views and listeners of one event."""

    def __init__(self, ap, scope):
        self.ap = ap
        self.scope = scope
        self._encoded: dict[DashboardUpload, str] = {}

    def components(self, chain, payload):
        """Pair trusted Host components with their exact serialized positions."""
        from ..agent.runner.dashboard_inputs import dashboard_upload

        if not isinstance(chain, MessageChain) or not isinstance(payload, list):
            return
        for index, component in enumerate(chain):
            if not isinstance(component, File) or (upload := dashboard_upload(component)) is None:
                continue
            owner = upload.context
            if (self.scope.instance_uuid, self.scope.workspace_uuid, self.scope.placement_generation) != (
                owner.instance_uuid,
                owner.workspace_uuid,
                owner.placement_generation,
            ):
                raise PermissionError('Dashboard document execution scope changed')
            yield index, component, payload[index], upload

    async def encode(self, upload):
        from ..agent.runner.dashboard_inputs import read_dashboard_upload
        from ..utils.image import encode_base64

        if upload not in self._encoded:
            result = await read_dashboard_upload(self.ap.artifact_service, upload)
            if result['metadata']['digest'] != upload.digest or len(result['content']) != upload.size:
                raise ValueError('Dashboard document changed')
            self._encoded[upload] = f'data:{upload.mime_type};base64,{await encode_base64(result["content"])}'
        return self._encoded[upload]

    async def inline(self, chain, payload):
        for _, _, node, upload in self.components(chain, payload):
            node['base64'] = await self.encode(upload)

    def event_views(self, event, payload):
        return [
            list(self.components(getattr(view, 'message_chain', None), wire.get('message_chain')))
            for view, wire in (
                (event, payload),
                (getattr(event, 'message_event', None), payload.get('message_event', {})),
            )
        ]

    async def materialize(self, views, admitted):
        originals = []
        for entries in views:
            saved = {}
            for index, component, node, upload in entries:
                node['base64'] = await self.encode(upload) if id(node) in admitted else ''
                saved[index] = component, node.copy()
            originals.append(saved)
        return originals

    @staticmethod
    def restore(event, payload, originals):
        """Only an unchanged component at its original position can retain the Host grant."""
        for target, wire, entries in (
            (event, payload, originals[0]),
            (getattr(event, 'message_event', None), payload.get('message_event', {}), originals[1]),
        ):
            if not entries or target is None:
                continue
            chain = target.message_chain
            returned = wire.get('message_chain', [])
            for index, (component, expected) in entries.items():
                if index < len(returned) and index < len(chain) and returned[index] == expected:
                    chain[index] = component
