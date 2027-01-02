"""Test worker admission before any Runner code can handle a task."""

import tomllib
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
def test_runner_sdk_floor_is_enforced_at_installation(name):
    root = Path(__file__).resolve().parents[1] / name
    meta = yaml.safe_load((root / "manifest.yaml").read_text())["metadata"]
    artifact = PluginArtifact("a" * 64, root, root, meta["author"], meta["name"], meta["version"])
    read = dependencies.PluginDependencyEnvironmentStore._read_requirements
    minimum = "0.7.38"
    if Version(version("langbot-plugin")) < Version(minimum):
        with pytest.raises(dependencies.DependencyEnvironmentPreparationError, match=minimum):
            read(artifact)
        return
    requirements, _ = read(artifact)
    assert not any(line.startswith("langbot-plugin") for line in requirements)


# First released Core whose pinned SDK satisfies each Runner floor. Space uses
# compatibility.langbot.min to serve older Cores the previous Runner version,
# so a floor above the minimum Core's SDK makes installs fail admission.
FIRST_CORE_WITH_SDK = {"0.7.37": "4.12.4"}


@pytest.mark.parametrize(
    "name",
    [
        "codex-agent",
        "claude-code-agent",
        "acp-agent-runner",
        "coze-agent",
        "dify-agent",
        "tbox-agent",
        "dashscope-agent",
        "deerflow-agent",
        "langflow-agent",
        "multica-agent",
        "n8n-agent",
        "weknora-agent",
    ],
)
def test_runner_minimum_core_matches_the_required_sdk(name):
    root = Path(__file__).resolve().parents[1] / name
    meta = yaml.safe_load((root / "manifest.yaml").read_text())["metadata"]
    line = next(
        line.strip()
        for line in (root / "requirements.txt").read_text().splitlines()
        if line.strip().startswith("langbot-plugin")
    )
    floor = line.split(">=", 1)[1].split(",", 1)[0].strip()
    minimum_core = meta.get("compatibility", {}).get("langbot", {}).get("min")
    assert minimum_core is not None, f"{name} must declare compatibility.langbot.min"
    if floor in FIRST_CORE_WITH_SDK:
        assert Version(str(minimum_core)) >= Version(FIRST_CORE_WITH_SDK[floor])
        return

    # The source checkout already pins 0.7.38. The 4.12.4 release shipped
    # 0.7.37 and must reject these candidates via worker admission above.
    # Updating the Core version forces a review of every staged manifest.
    project = tomllib.loads((root.parents[2] / "pyproject.toml").read_text())["project"]
    assert floor == "0.7.38"
    assert f"langbot-plugin=={floor}" in project["dependencies"]
    assert Version(str(minimum_core)) == Version(project["version"])
