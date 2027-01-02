"""Registry loading, and that the shipped YAML files stay valid."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.conftest import API_KEY

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_REGISTRIES = [
    REPO_ROOT / "registry" / "capabilities.yaml",
    REPO_ROOT / "registry" / "capabilities.conductor.yaml",
]


class TestRegistryLoading:
    def test_externally_callable_agents_are_listed(self, default_client):
        r = default_client.get("/api/v1/agents", headers={"X-API-Key": API_KEY})
        ids = {a["agent_id"] for a in r.json()["agents"]}
        assert ids == {"test-standard", "test-elevated"}

    def test_non_callable_agents_are_excluded(self, default_client):
        r = default_client.get("/api/v1/agents", headers={"X-API-Key": API_KEY})
        assert "test-hidden" not in {a["agent_id"] for a in r.json()["agents"]}

    def test_count_matches_listing(self, default_client):
        body = default_client.get(
            "/api/v1/agents", headers={"X-API-Key": API_KEY}
        ).json()
        assert body["count"] == len(body["agents"]) == 2

    def test_trust_level_is_surfaced(self, default_client):
        agents = default_client.get(
            "/api/v1/agents", headers={"X-API-Key": API_KEY}
        ).json()["agents"]
        by_id = {a["agent_id"]: a for a in agents}
        assert by_id["test-elevated"]["trust_level"] == "elevated"
        assert by_id["test-standard"]["trust_level"] == "standard"

    def test_health_reports_agent_count(self, default_client):
        assert default_client.get("/health").json()["agent_count"] == 2

    def test_missing_registry_raises(self, monkeypatch, tmp_path):
        import importlib

        monkeypatch.setenv("A2A_REGISTRY_PATH", str(tmp_path / "nope.yaml"))
        import src.agents as agents

        with pytest.raises(FileNotFoundError):
            importlib.reload(agents)

    def test_registry_without_agents_key_raises(self, monkeypatch, tmp_path):
        import importlib

        bad = tmp_path / "bad.yaml"
        bad.write_text("version: '1.0.0'\n")
        monkeypatch.setenv("A2A_REGISTRY_PATH", str(bad))
        import src.agents as agents

        with pytest.raises(ValueError):
            importlib.reload(agents)


class TestAgentCard:
    def test_card_lists_callable_agents(self, default_client):
        card = default_client.get("/.well-known/agent.json").json()
        assert {a["id"] for a in card["agents"]} == {"test-standard", "test-elevated"}

    def test_card_rate_limit_tracks_config(self, client):
        c = client(RATE_LIMIT_RPM="42")
        card = c.get("/.well-known/agent.json").json()
        assert card["rate_limits"]["requests_per_minute"] == 42
        assert card["rate_limits"]["requests_per_minute_per_key"] == 210
        assert all(a["rate_limit"] == card["rate_limits"] for a in card["agents"])


@pytest.mark.parametrize(
    "path", SHIPPED_REGISTRIES, ids=lambda p: str(p.relative_to(REPO_ROOT))
)
class TestShippedRegistries:
    """The YAML we ship must stay loadable and schema-valid."""

    def test_parses(self, path):
        assert path.exists(), f"{path} is missing"
        doc = yaml.safe_load(path.read_text())
        assert isinstance(doc, dict)
        assert isinstance(doc.get("agents"), list) and doc["agents"]

    def test_entries_have_required_fields(self, path):
        for entry in yaml.safe_load(path.read_text())["agents"]:
            assert entry.get("agent_id"), f"missing agent_id in {path.name}"
            assert entry.get("description"), f"missing description for {entry}"

    def test_callable_entries_declare_capabilities(self, path):
        for entry in yaml.safe_load(path.read_text())["agents"]:
            if not entry.get("externally_callable", True):
                continue
            caps = entry.get("capabilities")
            assert isinstance(caps, list) and caps, (
                f"{entry['agent_id']} in {path.name} declares no capabilities; it would "
                f"publish an empty list and match no discovery filter"
            )

    def test_capabilities_are_not_tool_names(self, path):
        """The defect this field replaced: capabilities WERE the tool list.

        Checked against the entry's own `allowed_tools` plus the Claude Code
        tool naming conventions, so it catches the mistake in data as well as
        in code.
        """
        for entry in yaml.safe_load(path.read_text())["agents"]:
            caps = entry.get("capabilities") or []
            tools = set(entry.get("allowed_tools") or [])
            overlap = set(caps) & tools
            assert not overlap, (
                f"{entry['agent_id']} in {path.name} lists {sorted(overlap)} as both a "
                f"capability and a tool"
            )
            for capability in caps:
                assert not capability.startswith("mcp__"), (
                    f"{entry['agent_id']} in {path.name}: '{capability}' is an MCP tool "
                    f"name, not a task type"
                )
                assert capability == capability.lower(), (
                    f"{entry['agent_id']} in {path.name}: '{capability}' is not lower "
                    f"snake_case; tool names are CamelCase and capabilities must not be"
                )

    def test_capability_terms_are_shared_vocabulary(self, path):
        """Callers match exactly, so near-synonyms are silent misses.

        Not a spelling check — it pins the SHAPE (lower snake_case, no spaces,
        no punctuation) so `code review`, `code-review` and `Code_Review`
        cannot coexist with `code_review` in one registry.
        """
        import re

        term = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
        for entry in yaml.safe_load(path.read_text())["agents"]:
            for capability in entry.get("capabilities") or []:
                assert term.match(capability), (
                    f"{entry['agent_id']} in {path.name}: '{capability}' is not a "
                    f"snake_case term"
                )

    def test_trust_levels_are_known(self, path):
        for entry in yaml.safe_load(path.read_text())["agents"]:
            assert entry.get("trust_level", "standard") in {"standard", "elevated"}

    def test_agent_ids_are_unique(self, path):
        ids = [e["agent_id"] for e in yaml.safe_load(path.read_text())["agents"]]
        assert len(ids) == len(set(ids))

    def test_no_owner_specific_residue(self, path):
        """The default registry must not re-acquire environment-specific paths."""
        text = path.read_text()
        for pattern in ("/Users/", "${HOME}/Code", "host.docker.internal"):
            assert pattern not in text, f"{pattern} found in {path.name}"

    def test_does_not_document_the_ignored_trust_header(self, path):
        """X-Trust-Level is never read; ELEVATED_API_KEYS is the control."""
        assert "X-Trust-Level" not in path.read_text(), path.name
