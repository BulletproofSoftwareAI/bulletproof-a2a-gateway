"""The shipped registries and env example carry the documented placeholders only.

The registries were ported from a live deployment whose own values (its gateway
port and the name it registered its memory MCP server under) do not belong in a
public example. These tests pin the documented placeholders so a re-port cannot
bring the deployment's values back silently:

- ``gateway_port`` is 8100 in every shipped registry, matching ``PORT=8100`` in
  ``.env.example``, the Dockerfile and docs/ADMINISTRATOR.md ("The port story is
  unified on 8100").
- every MCP tool in ``allowed_tools`` names one of the example servers the
  conductor registry documents (``mcp__memory__*``, ``mcp__n8n-mcp__*``).
- neither of the deployment's retired values (a port number and an MCP server
  name) appears anywhere in the shipped registry or env example text. They are
  held as SHA-256 digests, so this file does not republish them.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRIES = sorted((REPO_ROOT / "registry").glob("*.yaml"))
ENV_EXAMPLE = REPO_ROOT / ".env.example"
CONDUCTOR_REGISTRY = REPO_ROOT / "registry" / "capabilities.conductor.yaml"

DOCUMENTED_PORT = 8100
EXAMPLE_MCP_SERVERS = {"memory", "n8n-mcp"}
# (length, sha256 hex) of each retired deployment value.
FORBIDDEN_DIGESTS = (
    (4, "33d9f4526b23543c77260989ff4439aca18cff76c61511b6987816f1e9fc6c32"),
    (13, "c040c5a65fdb91143944def084d1a1d1dd16973552fecf60ad94b70e2e11de91"),
)
MCP_TOOL_RE = re.compile(r"^mcp__(?P<server>.+?)__(?P<tool>[^_].*)$")


def _find_digests(text: str, digests=FORBIDDEN_DIGESTS) -> list[int]:
    """Offsets in ``text`` where a substring hashes to one of ``digests``."""
    hits = []
    for length, digest in digests:
        for i in range(len(text) - length + 1):
            if hashlib.sha256(text[i : i + length].encode("utf-8")).hexdigest() == digest:
                hits.append(i)
    return hits


def test_digest_search_finds_a_planted_value():
    """Non-vacuity: the search really locates a substring by its digest."""
    needle = "planted-value"
    digests = ((len(needle), hashlib.sha256(needle.encode()).hexdigest()),)
    assert _find_digests(f"port: 1\nserver: {needle}\n", digests) == [16]
    assert _find_digests("nothing to see", digests) == []


def _ids(paths):
    return [p.relative_to(REPO_ROOT).as_posix() for p in paths]


def test_registries_found():
    names = {p.name for p in REGISTRIES}
    assert {"capabilities.yaml", "capabilities.conductor.yaml"} <= names, names


@pytest.mark.parametrize("path", REGISTRIES + [ENV_EXAMPLE], ids=_ids(REGISTRIES + [ENV_EXAMPLE]))
def test_no_deployment_values_in_text(path):
    text = path.read_text(encoding="utf-8")
    hits = _find_digests(text)
    assert not hits, f"{path.name} contains a retired deployment value at offset(s) {hits}"


@pytest.mark.parametrize("path", REGISTRIES, ids=_ids(REGISTRIES))
def test_gateway_port_is_the_documented_placeholder(path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["gateway_port"] == DOCUMENTED_PORT, path.name


def test_env_example_port_matches():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(rf"^PORT={DOCUMENTED_PORT}$", text, re.M), "PORT in .env.example"


@pytest.mark.parametrize("path", REGISTRIES, ids=_ids(REGISTRIES))
def test_mcp_tools_use_example_server_names(path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    servers = set()
    for agent in data.get("agents") or []:
        for tool in agent.get("allowed_tools") or []:
            if tool.startswith("mcp__"):
                m = MCP_TOOL_RE.match(tool)
                assert m, f"{agent['agent_id']}: malformed MCP tool name {tool!r}"
                servers.add(m.group("server"))
    unexpected = servers - EXAMPLE_MCP_SERVERS
    assert not unexpected, f"{path.name}: MCP server names outside the documented examples: {unexpected}"


def test_conductor_registry_uses_and_documents_the_examples():
    text = CONDUCTOR_REGISTRY.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    tools = {t for a in data["agents"] for t in (a.get("allowed_tools") or [])}
    # Non-vacuity: the example servers really are used, so the check above has teeth.
    assert any(t.startswith("mcp__memory__") for t in tools)
    assert any(t.startswith("mcp__n8n-mcp__") for t in tools)
    assert "(mcp__memory__*, mcp__n8n-mcp__*) are examples" in text
