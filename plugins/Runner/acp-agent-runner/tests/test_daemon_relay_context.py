"""ACP serialization of daemon bridge configuration."""

import types

from langbot_plugin.api.agent_tools.coding_relay import LocalMCPProxy


def test_local_proxy_serializes_authenticated_http_headers():
    from pkg.session import mcp_server_to_acp

    proxy = LocalMCPProxy(types.SimpleNamespace(), "job-1")
    proxy._server = types.SimpleNamespace(server_address=("127.0.0.1", 12345))

    assert proxy.token
    assert proxy.server_config() == {
        "name": proxy.server_name,
        "type": "http",
        "transport": "http",
        "url": "http://127.0.0.1:12345/mcp",
        "headers": {
            "Authorization": f"Bearer {proxy.token}",
            "X-LangBot-Agent-MCP-Token": proxy.token,
        },
    }
    assert mcp_server_to_acp(proxy.mcp_server()) == {
        "name": proxy.server_name,
        "type": "http",
        "url": "http://127.0.0.1:12345/mcp",
        "headers": [
            {"name": "Authorization", "value": f"Bearer {proxy.token}"},
            {"name": "X-LangBot-Agent-MCP-Token", "value": proxy.token},
        ],
    }


def test_mcp_server_to_acp_uses_name_value_arrays():
    from langbot_plugin.api.agent_tools.mcp_config import AgentMCPServerConfig
    from pkg.session import mcp_server_to_acp

    http = AgentMCPServerConfig.http(name="lb", url="http://x/mcp", headers={"Authorization": "Bearer t"})
    assert mcp_server_to_acp(http)["headers"] == [{"name": "Authorization", "value": "Bearer t"}]
    stdio = AgentMCPServerConfig.stdio(name="lb", command="python", args=["-m", "x"], env={"A": "1"})
    assert mcp_server_to_acp(stdio) == {
        "name": "lb",
        "type": "stdio",
        "command": "python",
        "args": ["-m", "x"],
        "env": [{"name": "A", "value": "1"}],
    }
