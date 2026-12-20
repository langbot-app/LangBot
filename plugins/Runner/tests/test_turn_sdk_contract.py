"""Test worker admission before any Runner code can handle a task."""

from importlib.metadata import version
from pathlib import Path

import pytest
import yaml
from langbot_plugin.runtime.plugin import dependency_environment as dependencies
from langbot_plugin.runtime.plugin.artifact import PluginArtifact
from packaging.version import Version


@pytest.mark.parametrize(
    "name",
    [
        "LocalAgent",
        "codex-agent",
        "claude-code-agent",
        "acp-agent-runner",
        "coze-agent",
        "dashscope-agent",
        "deerflow-agent",
        "dify-agent",
        "langflow-agent",
        "multica-agent",
        "n8n-agent",
        "tbox-agent",
        "weknora-agent",
    ],
)
def test_turn_api_is_required_at_installation(name):
    root = Path(__file__).resolve().parents[1] / name
    meta = yaml.safe_load((root / "manifest.yaml").read_text())["metadata"]
    artifact = PluginArtifact("a" * 64, root, root, meta["author"], meta["name"], meta["version"])
    read = dependencies.PluginDependencyEnvironmentStore._read_requirements
    if Version(version("langbot-plugin")) < Version("0.7.37"):
        with pytest.raises(dependencies.DependencyEnvironmentPreparationError, match="0.7.37"):
            read(artifact)
        return
    requirements, _ = read(artifact)
    assert not any(line.startswith("langbot-plugin") for line in requirements)
