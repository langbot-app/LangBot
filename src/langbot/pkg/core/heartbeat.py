"""Assemble anonymous heartbeat snapshots from live Core registries."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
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


_KB_MODE_FIELDS = {
    'full_text': 'kb_full_text_count',
    'vector': 'kb_vector_count',
    'hybrid': 'kb_hybrid_count',
    'legacy': 'kb_legacy_count',
}


def _knowledge_engine_id(kb) -> str:
    try:
        return kb.get_knowledge_engine_plugin_id()[:64]
    except Exception:
        return ''


def _knowledge_mode_field(kb) -> str | None:
    try:
        return _KB_MODE_FIELDS.get(kb.knowledge_base_entity.retrieval_mode)
    except (AttributeError, TypeError):
        return None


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
        knowledge = self._knowledge_resources(active)
        snapshots: list[WorkspaceSnapshot] = []
        for workspace_uuid, binding in sorted(active.items()):
            features = self._instance_features()
            if cloud_runtime:
                features.update(resources[workspace_uuid])
            else:
                features.update(await self._standalone_resources(workspace_uuid))
            features.update(knowledge[workspace_uuid])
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
            'vdb': config.get('vdb', {}).get('use', 'chroma'),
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

    def _knowledge_resources(self, active: dict[str, WorkspaceExecutionBinding]) -> dict[str, dict]:
        """Count loaded bases in one pass. Standalone keeps its separate database total."""
        fields = list(_KB_MODE_FIELDS.values())
        cloud = self.cloud_runtime
        if cloud:
            fields.append('knowledge_base_count')
        counts: dict[str, dict] = {ws: dict.fromkeys(fields, 0) for ws in active}
        engines = defaultdict(set)
        try:
            for kb in self.rag.knowledge_bases.values():
                ws = kb.execution_context.workspace_uuid
                if ws not in counts:
                    continue
                if cloud:
                    counts[ws]['knowledge_base_count'] += 1
                if engine := _knowledge_engine_id(kb):
                    engines[ws].add(engine)
                if field := _knowledge_mode_field(kb):
                    counts[ws][field] += 1
        except Exception:
            # Discard partial snapshots so an unavailable registry never looks empty.
            return {ws: {**dict.fromkeys(fields, -1), 'kb_engines': []} for ws in active}
        for ws, resource in counts.items():
            resource['kb_engines'] = sorted(engines.get(ws, ()))[:16]
        return counts

    def _cloud_resources(self, active: dict[str, WorkspaceExecutionBinding]) -> dict[str, dict]:
        """Scan each live registry once per pass, including late registrations."""
        counts: dict[str, dict] = {
            ws: {
                'pipeline_count': 0,
                'kb_file_count': -1,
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
        for session in self.tools.mcp_tool_loader.sessions.values():
            ws = session.execution_context.workspace_uuid
            if ws in counts:
                counts[ws]['mcp_server_count'] += 1
        for ws, skill_count in self.skills.iter_cached_skill_counts():
            if ws in counts:
                counts[ws]['skill_count'] += skill_count
        for ws, resource in counts.items():
            resource.update(bot_features(bots.get(ws, ())))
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
        return features
