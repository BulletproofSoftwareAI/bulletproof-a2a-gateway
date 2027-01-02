"""MCP JSON-RPC bridge."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.adapters.mcp_bridge import TOOL_NAME_RE, agent_id_for_tool, tool_name_for_agent
from tests.conftest import API_KEY, ELEVATED_KEY

AUTH = {"X-API-Key": API_KEY}

REPO_ROOT = Path(__file__).resolve().parent.parent
CONDUCTOR_REGISTRY = REPO_ROOT / "registry" / "capabilities.conductor.yaml"


def rpc(client, method, params=None, req_id=1, headers=None):
    body = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={**AUTH, **(headers or {})})


class TestMcpAuth:
    def test_requires_api_key(self, default_client):
        r = default_client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert r.status_code == 401

    def test_rejects_wrong_key(self, default_client):
        r = default_client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"X-API-Key": "bad"},
        )
        assert r.status_code == 403


class TestInitialize:
    def test_returns_protocol_and_server_info(self, default_client):
        result = rpc(default_client, "initialize").json()["result"]
        assert result["protocolVersion"]
        assert result["serverInfo"]["name"]
        assert "tools" in result["capabilities"]

    def test_server_info_reports_the_release_version(self, default_client):
        from src import __version__

        result = rpc(default_client, "initialize").json()["result"]
        assert result["serverInfo"]["version"] == __version__

    def test_echoes_request_id(self, default_client):
        assert rpc(default_client, "initialize", req_id=99).json()["id"] == 99


class TestToolsList:
    def test_lists_callable_agents_only(self, default_client):
        tools = rpc(default_client, "tools/list").json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"test-standard", "test-elevated"}

    def test_tools_declare_input_schema(self, default_client):
        tools = rpc(default_client, "tools/list").json()["result"]["tools"]
        for tool in tools:
            schema = tool["inputSchema"]
            assert schema["type"] == "object"
            assert "prompt" in schema["properties"]
            assert "prompt" in schema["required"]

    def test_trust_level_is_annotated(self, default_client):
        tools = {t["name"]: t for t in rpc(default_client, "tools/list").json()["result"]["tools"]}
        assert tools["test-elevated"]["annotations"]["trust_level"] == "elevated"


class TestToolsCall:
    def test_invokes_a_standard_agent(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-standard", "arguments": {"prompt": "hi", "caller_id": "c1"}},
        )
        result = r.json()["result"]
        assert result["isError"] is False
        assert result["content"][0]["type"] == "text"
        assert "hi" in result["content"][0]["text"]

    def test_elevated_agent_denied_without_trust_header(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-elevated", "arguments": {"prompt": "hi", "caller_id": "c2"}},
        )
        assert "error" in r.json()
        assert "elevated" in r.json()["error"]["message"].lower()

    def test_elevated_agent_rejected_even_with_forged_trust_header(self, default_client):
        # A standard key cannot self-promote by asserting the header — that
        # was the bypass this check previously had.
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-elevated", "arguments": {"prompt": "hi", "caller_id": "c3"}},
            headers={"X-Trust-Level": "elevated"},
        )
        assert "error" in r.json()

    def test_elevated_agent_allowed_for_elevated_key(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-elevated", "arguments": {"prompt": "hi", "caller_id": "c3"}},
            headers={"X-API-Key": ELEVATED_KEY},
        )
        assert "result" in r.json()

    def test_non_dict_params_is_invalid_params(self, default_client):
        r = rpc(default_client, "tools/call", ["not", "a", "dict"])
        assert r.json()["error"]["code"] == -32602

    def test_unknown_tool_is_method_not_found(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "nope", "arguments": {"prompt": "hi", "caller_id": "c4"}},
        )
        assert r.json()["error"]["code"] == -32601

    def test_hidden_agent_is_not_callable(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-hidden", "arguments": {"prompt": "hi", "caller_id": "c5"}},
        )
        assert "error" in r.json()

    def test_missing_prompt_is_invalid_params(self, default_client):
        r = rpc(
            default_client,
            "tools/call",
            {"name": "test-standard", "arguments": {"caller_id": "c6"}},
        )
        assert r.json()["error"]["code"] == -32602

    def test_missing_name_is_invalid_params(self, default_client):
        r = rpc(default_client, "tools/call", {"arguments": {"prompt": "hi"}})
        assert r.json()["error"]["code"] == -32602

    def test_rate_limit_surfaces_as_json_rpc_error(self, client):
        c = client(RATE_LIMIT_RPM="2")
        args = {"name": "test-standard", "arguments": {"prompt": "hi", "caller_id": "rl"}}
        for _ in range(2):
            rpc(c, "tools/call", args)
        assert "error" in rpc(c, "tools/call", args).json()


class TestMalformedRequests:
    """Malformed input gets a JSON-RPC error, never an HTTP 500."""

    @pytest.mark.parametrize(
        "body",
        [b"{not json", b"", b"\xff\xfe\x00garbage"],
        ids=["truncated", "empty", "not-utf8"],
    )
    def test_unparseable_body_is_parse_error(self, default_client, body):
        r = default_client.post(
            "/mcp", content=body, headers={**AUTH, "Content-Type": "application/json"}
        )
        assert r.status_code == 200
        assert r.json()["error"]["code"] == -32700
        assert r.json()["id"] is None

    def test_non_object_body_is_parse_error(self, default_client):
        r = default_client.post("/mcp", json=[1, 2], headers=AUTH)
        assert r.json()["error"]["code"] == -32700

    @pytest.mark.parametrize("arguments", [[1], "prompt", 7, True])
    def test_non_object_arguments_is_invalid_params(self, default_client, arguments):
        r = rpc(default_client, "tools/call", {"name": "test-standard", "arguments": arguments})
        assert r.status_code == 200
        assert r.json()["error"]["code"] == -32602


class TestArgumentLimits:
    """The bridge enforces the inputSchema it publishes, as REST does via pydantic."""

    @staticmethod
    def _call(c, **arguments):
        return rpc(c, "tools/call", {"name": "test-standard", "arguments": arguments})

    def test_prompt_at_the_limit_is_accepted(self, default_client):
        r = self._call(default_client, prompt="x" * 100000, caller_id="lim1")
        assert r.json()["result"]["isError"] is False

    def test_prompt_over_the_limit_is_rejected(self, default_client):
        r = self._call(default_client, prompt="x" * 100001, caller_id="lim2")
        assert r.json()["error"]["code"] == -32602

    def test_context_over_the_limit_is_rejected(self, default_client):
        r = self._call(default_client, prompt="hi", context="x" * 100001, caller_id="lim3")
        assert r.json()["error"]["code"] == -32602

    def test_non_string_context_is_rejected(self, default_client):
        r = self._call(default_client, prompt="hi", context={"a": 1}, caller_id="lim4")
        assert r.json()["error"]["code"] == -32602

    def test_caller_id_at_the_limit_is_accepted(self, default_client):
        r = self._call(default_client, prompt="hi", caller_id="c" * 256)
        assert r.json()["result"]["isError"] is False

    def test_caller_id_over_the_limit_is_rejected(self, default_client):
        r = self._call(default_client, prompt="hi", caller_id="c" * 257)
        assert r.json()["error"]["code"] == -32602

    def test_non_string_caller_id_is_rejected(self, default_client):
        r = self._call(default_client, prompt="hi", caller_id=12345)
        assert r.json()["error"]["code"] == -32602

    def test_non_string_prompt_is_rejected(self, default_client):
        r = self._call(default_client, prompt=["hi"], caller_id="lim5")
        assert r.json()["error"]["code"] == -32602

    def test_unknown_argument_is_rejected(self, default_client):
        """inputSchema publishes additionalProperties: false."""
        r = self._call(default_client, prompt="hi", caller_id="lim6", model="other")
        assert r.json()["error"]["code"] == -32602

    def test_omitted_caller_id_still_defaults(self, default_client):
        r = self._call(default_client, prompt="hi")
        assert r.json()["result"]["isError"] is False

    def test_rejected_call_creates_no_rate_limit_entry(self, app_env):
        from fastapi.testclient import TestClient

        main = app_env()
        import src.rate_limiter as rl

        c = TestClient(main.app)
        self._call(c, prompt="hi", caller_id="c" * 257)
        assert "c" * 257 not in rl.rate_limiter._callers.entries

    def test_schema_limits_match_the_rest_model(self, app_env):
        """One set of limits for both channels; the published schema says the same."""
        main = app_env()
        import src.adapters.mcp_bridge as bridge

        rest = main.InvokeRequest.model_json_schema()["properties"]
        mcp = bridge._tool_for_agent("test-standard")["inputSchema"]["properties"]
        assert mcp["prompt"]["maxLength"] == rest["prompt"]["maxLength"]
        assert mcp["prompt"]["minLength"] == rest["prompt"]["minLength"]
        assert mcp["caller_id"]["maxLength"] == rest["caller_id"]["maxLength"]
        # MCP caller_id is optional (missing or empty means the default); REST requires one.
        assert "minLength" not in mcp["caller_id"] and mcp["caller_id"]["default"] == bridge.DEFAULT_MCP_CALLER_ID
        assert bridge._tool_for_agent("test-standard")["inputSchema"]["required"] == ["prompt"]
        rest_context_max = next(
            s["maxLength"] for s in rest["context"]["anyOf"] if s.get("type") == "string"
        )
        assert mcp["context"]["maxLength"] == rest_context_max


class TestToolNames:
    """Published tool names must satisfy the Anthropic/OpenAI tool-name rule
    (^[a-zA-Z0-9_-]{1,64}$). The conductor registry's plugin-qualified ids
    carry a colon, so a client forwarding tools/list unchanged to the model API
    would get a 400 back if the raw id were published.
    """

    @staticmethod
    def conductor_ids():
        doc = yaml.safe_load(CONDUCTOR_REGISTRY.read_text())
        ids = [e["agent_id"] for e in doc["agents"]]
        assert ids, f"{CONDUCTOR_REGISTRY} lists no agents"
        return ids

    def test_raw_ids_would_be_rejected_by_a_client(self):
        qualified = [i for i in self.conductor_ids() if ":" in i]
        assert qualified, "expected plugin-qualified ids in the conductor registry"
        for agent_id in qualified:
            assert not TOOL_NAME_RE.match(agent_id)

    def test_every_registry_id_maps_to_a_legal_tool_name(self):
        for agent_id in self.conductor_ids():
            name = tool_name_for_agent(agent_id)
            assert TOOL_NAME_RE.match(name), f"{agent_id} -> {name} is not a legal tool name"

    def test_mapping_round_trips_every_registry_id(self):
        for agent_id in self.conductor_ids():
            assert agent_id_for_tool(tool_name_for_agent(agent_id)) == agent_id

    def test_mapping_stays_injective(self):
        ids = self.conductor_ids()
        assert len({tool_name_for_agent(i) for i in ids}) == len(set(ids))

    def test_no_shipped_id_needs_truncation(self):
        """Truncation would risk collapsing two ids onto one tool name; the
        mapping does none, and this asserts none is needed."""
        assert max(len(tool_name_for_agent(i)) for i in self.conductor_ids()) <= 64

    def test_unqualified_ids_are_published_unchanged(self):
        assert tool_name_for_agent("test-standard") == "test-standard"


class TestQualifiedIdsOverTheBridge:
    """End to end with a registry whose ids need mapping."""

    AGENT_ID = "conductor-dev:conductor-architect"
    TOOL_NAME = "conductor-dev__conductor-architect"

    @pytest.fixture
    def qualified_client(self, client, tmp_path):
        registry = tmp_path / "capabilities.qualified.yaml"
        registry.write_text(
            yaml.safe_dump(
                {
                    "version": "1.0.0",
                    "agents": [
                        {
                            "agent_id": self.AGENT_ID,
                            "description": "A plugin-qualified test agent.",
                            "trust_level": "standard",
                            "capabilities": ["architecture_design"],
                            "allowed_tools": ["Read"],
                        }
                    ],
                }
            )
        )
        return client(A2A_REGISTRY_PATH=str(registry))

    def test_tools_list_publishes_the_mapped_name(self, qualified_client):
        tools = rpc(qualified_client, "tools/list").json()["result"]["tools"]
        assert [t["name"] for t in tools] == [self.TOOL_NAME]

    def test_the_real_id_stays_visible_in_annotations(self, qualified_client):
        tools = rpc(qualified_client, "tools/list").json()["result"]["tools"]
        assert tools[0]["annotations"]["title"] == self.AGENT_ID

    def test_tools_call_accepts_the_mapped_name(self, qualified_client):
        r = rpc(
            qualified_client,
            "tools/call",
            {"name": self.TOOL_NAME, "arguments": {"prompt": "hi", "caller_id": "cq1"}},
        )
        result = r.json()["result"]
        assert result["isError"] is False
        # The echo executor reports the agent id it was invoked with, so this
        # also proves the name was translated back before dispatch.
        assert f"agent={self.AGENT_ID}" in result["content"][0]["text"]

    def test_tools_call_still_accepts_the_raw_id(self, qualified_client):
        r = rpc(
            qualified_client,
            "tools/call",
            {"name": self.AGENT_ID, "arguments": {"prompt": "hi", "caller_id": "cq2"}},
        )
        assert r.json()["result"]["isError"] is False

    def test_unknown_mapped_name_is_method_not_found(self, qualified_client):
        r = rpc(
            qualified_client,
            "tools/call",
            {"name": "conductor-dev__nope", "arguments": {"prompt": "hi", "caller_id": "cq3"}},
        )
        assert r.json()["error"]["code"] == -32601


class TestUnknownMethod:
    def test_returns_method_not_found(self, default_client):
        assert rpc(default_client, "no/such/method").json()["error"]["code"] == -32601
