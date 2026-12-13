"""Assemble anonymous heartbeat snapshots from live Core registries."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..persistence import heartbeat as stored
from ..telemetry.heartbeat import WorkspaceSnapshot, bot_features

if TYPE_CHECKING:
    from ..alerts.service import AlertService
    from ..box.service import BoxService
    from ..config.manager import ConfigManager
    from ..persistence.mgr import PersistenceManager
    from ..pipeline.pipelinemgr import PipelineManager
    from ..platform.botmgr import PlatformManager
    from ..plugin.connector import PluginRuntimeConnector
    from ..provider.tools.toolmgr import ToolManager
    from ..rag.knowledge.kbmgr import RAGManager
    from ..skill.manager import SkillManager
    from ..workspace.entities import WorkspaceExecutionBinding
    from ..workspace.service import WorkspaceService


_KB_MODES = ('full_text', 'vector', 'hybrid', 'legacy')


def _count_knowledge(kb, features: dict, engines: set[str]) -> None:
    """Use only loaded settings. Never emit arbitrary mode names or per-base details."""
    with suppress(Exception):
        if engine := kb.get_knowledge_engine_plugin_id()[:64]:
            engines.add(engine)
    with suppress(Exception):
        mode = kb.knowledge_base_entity.retrieval_mode
        if mode in _KB_MODES:
            features[f'kb_{mode}_count'] += 1


@dataclass(kw_only=True, slots=True, frozen=True)
class RuntimeHeartbeatSource:
    """Keep the managers, never their current registry views or Workspace list."""

    config: ConfigManager
    persistence: PersistenceManager
    workspaces: WorkspaceService
    platform: PlatformManager
    pipelines: PipelineManager
    plugins: PluginRuntimeConnector
    tools: ToolManager
    rag: RAGManager
    skills: SkillManager
    box: BoxService | None
    alerts: AlertService | None
    enabled: Callable[[], bool]
    set_default_workspace: Callable[[str], None]

    @property
    def cloud_runtime(self) -> bool:
        return getattr(getattr(self.persistence, 'mode', None), 'value', None) == 'cloud_runtime'

    async def snapshots(self) -> list[WorkspaceSnapshot]:
        bindings = await self.workspaces.list_active_execution_bindings()
        active = {binding.workspace_uuid: binding for binding in bindings}
        cloud_runtime = self.cloud_runtime
        if len(active) == 1 and not cloud_runtime:
            self.set_default_workspace(next(iter(active)))
        resources = self._cloud_resources(active) if cloud_runtime else {}
        snapshots: list[WorkspaceSnapshot] = []
        for workspace_uuid, binding in sorted(active.items()):
            features = self._instance_features()
            if cloud_runtime:
                features.update(resources[workspace_uuid])
            else:
                features.update(await self._standalone_resources(workspace_uuid))
            features.update(await stored.workspace_counts(self.persistence, workspace_uuid))
            if self.enabled() and self.alerts is not None:
                try:
                    await asyncio.wait_for(self.alerts.record_heartbeat_state(workspace_uuid), timeout=1.0)
                except Exception:
                    pass
            snapshots.append(
                WorkspaceSnapshot(workspace_uuid, getattr(binding, 'workspace_created_at', None), features)
            )
        return snapshots

    def _instance_features(self) -> dict:
        config = self.config.data if self.config else {}
        features = {
            'database': config.get('database', {}).get('use', 'sqlite'),
            'vdb': (config.get('vdb') or {}).get('use') or 'none',
        }
        if self.box is not None:
            try:
                features['box'] = {
                    'enabled': bool(self.box.enabled),
                    'available': bool(self.box.available),
                    'backend': config.get('box', {}).get('backend', 'local'),
                    'shares_fs': False,
                }
            except Exception:
                pass
        return features

    def _cloud_resources(self, active: dict[str, WorkspaceExecutionBinding]) -> dict[str, dict]:
        """Scan each live registry once per pass, including late registrations."""
        counts: dict[str, dict] = {
            ws: {
                'pipeline_count': 0,
                'knowledge_base_count': 0,
                'kb_file_count': -1,
                **{f'kb_{mode}_count': 0 for mode in _KB_MODES},
                'plugin_count': self.plugins.installation_count(ws),
                'mcp_server_count': 0,
                'skill_count': 0,
                'execution_generation': binding.placement_generation,
            }
            for ws, binding in active.items()
        }
        bots = defaultdict(list)
        for bot in self.platform.bots:
            if bot.workspace_uuid in counts:
                bots[bot.workspace_uuid].append(bot)
        for pipeline in self.pipelines.pipelines:
            if pipeline.workspace_uuid in counts:
                counts[pipeline.workspace_uuid]['pipeline_count'] += 1
        engines = defaultdict(set)
        for kb in self.rag.knowledge_bases.values():
            ws = kb.execution_context.workspace_uuid
            if ws in counts:
                counts[ws]['knowledge_base_count'] += 1
                _count_knowledge(kb, counts[ws], engines[ws])
        for session in self.tools.mcp_tool_loader.sessions.values():
            ws = session.execution_context.workspace_uuid
            if ws in counts:
                counts[ws]['mcp_server_count'] += 1
        for ws, skill_count in self.skills.iter_cached_skill_counts():
            if ws in counts:
                counts[ws]['skill_count'] += skill_count
        for ws, resource in counts.items():
            resource.update(bot_features(bots.get(ws, ())))
            resource['kb_engines'] = sorted(engines.get(ws, ()))[:16]
            resource['extension_count'] = resource['plugin_count'] + resource['mcp_server_count']
        return counts

    async def _standalone_resources(self, workspace_uuid: str) -> dict:
        features = {}
        try:
            bots = self.platform.bots
            features['bot_count'] = len(bots)
            features.update(bot_features(bots))
        except Exception:
            pass
        features.update(
            await stored.standalone_counts(self.persistence, workspace_uuid, include_bots='bot_count' not in features)
        )
        if self.plugins is not None:
            try:
                features['plugin_count'] = len(await self.plugins.list_plugins())
            except Exception:
                features['plugin_count'] = -1
        if self.skills is not None:
            try:
                features['skill_count'] = self.skills.total_cached_skill_count()
            except Exception:
                pass
        try:
            engines = set()
            features.update({f'kb_{mode}_count': 0 for mode in _KB_MODES})
            for kb in self.rag.knowledge_bases.values():
                if kb.execution_context.workspace_uuid == workspace_uuid:
                    _count_knowledge(kb, features, engines)
            features['kb_engines'] = sorted(engines)[:16]
        except Exception:
            features['kb_engines'] = []
            features.update({f'kb_{mode}_count': -1 for mode in _KB_MODES})
        return features
