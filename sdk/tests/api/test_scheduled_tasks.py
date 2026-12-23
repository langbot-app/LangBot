from langbot_plugin.api.definition.plugin import BasePlugin
from langbot_plugin.api.entities.context import ScheduledTaskContext
from langbot_plugin.api.entities.permissions import PluginPermissions
from langbot_plugin.runtime.plugin.container import (
    PluginContainer,
    RuntimeContainerStatus,
)
from langbot_plugin.api.definition.components.manifest import ComponentManifest


class ExamplePlugin(BasePlugin):
    @BasePlugin.schedule_handler("daily")
    async def daily(self, context: ScheduledTaskContext):
        return {"task": context.task_uuid}


def test_schedule_handler_is_collected_and_serialized():
    plugin = ExamplePlugin()
    assert ExamplePlugin.schedule_handler_keys() == ("daily",)
    assert plugin.get_schedule_handler("daily") is not None

    container = PluginContainer.model_construct(
        manifest=ComponentManifest.model_construct(),
        plugin_instance=plugin,
        enabled=True,
        priority=0,
        plugin_config={},
        status=RuntimeContainerStatus.INITIALIZED,
        components=[],
    )
    assert container.model_dump()["handler_keys"] == ["daily"]


def test_scheduled_agent_manifest_preserves_independent_delegated_permissions():
    for capability in ("schedule.sandbox", "schedule.plugin_tools"):
        declaration = {
            "workspace_operations": ["schedule.create"],
            "capabilities": [capability],
        }
        assert (
            PluginPermissions.model_validate(declaration).model_dump(exclude_none=True)
            == declaration
        )


def test_scheduled_agent_manifest_supports_both_delegations():
    declaration = {
        "workspace_operations": ["schedule.create"],
        "capabilities": ["schedule.sandbox", "schedule.plugin_tools"],
    }
    assert (
        PluginPermissions.model_validate(declaration).model_dump(exclude_none=True)
        == declaration
    )
