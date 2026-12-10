"""Local file support for SDKs with run-scoped file transfer."""

from langbot_plugin.api.agent_tools.local_inputs import deliver_attachments
from langbot_plugin.api.agent_tools.local_outputs import LocalOutputs, LocalOutputToolsMixin

from pkg.native_cli import ClaudeCodeExternalTools


class ClaudeLocalTools(LocalOutputToolsMixin, ClaudeCodeExternalTools):
    """Add explicit file selection alongside Claude's existing question and asset tools."""


async def prepare_files(ctx, runner, config, cleanup):
    caps = ctx.context.available_apis
    attachments = ""
    if ctx.input.attachments and (getattr(caps, "input_attachment_chunks", False) or caps.input_attachments):
        attachments = await deliver_attachments(ctx, lambda: runner.get_run_api(ctx), config)
    outputs = await cleanup.enter_async_context(
        LocalOutputs.for_run(ctx, config["workspace"], enabled=config["local_output_files"])
    )
    return attachments, outputs
