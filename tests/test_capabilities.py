"""The `capabilities` / `allowed_tools` split.

These two lists are different vocabularies aimed at different audiences, and
the gateway used to publish the tool list under the name `capabilities` on the
public agent card. That had two consequences, and each has a test here:

  * a caller filtering discovery by capability compared task types against
    "Read" and "Bash" and matched nothing, and
  * an endpoint that takes no API key advertised which agents can execute
    commands or write files.

The invariant worth defending long after the details are forgotten is
`test_public_card_never_publishes_a_tool_name`: it derives the forbidden values
from each agent's own tool list rather than from a hardcoded list, so it keeps
holding for agents and tools that do not exist yet.
"""

from __future__ import annotations

import importlib
import os
import textwrap
from pathlib import Path

import pytest

from tests.conftest import API_KEY

REPO_ROOT = Path(__file__).resolve().parent.parent


def _reload_agents_with(monkeypatch, tmp_path: Path, body: str):
    """Point the loader at a registry built from `body` and re-import it."""
    registry = tmp_path / "capabilities.yaml"
    registry.write_text(textwrap.dedent(body))
    monkeypatch.setenv("A2A_REGISTRY_PATH", str(registry))
    import src.agents as agents

    return importlib.reload(agents)


class TestPublicAgentCard:
    """`GET /.well-known/agent.json` — no authentication required."""

    def test_card_publishes_capabilities(self, default_client):
        card = default_client.get("/.well-known/agent.json").json()
        by_id = {a["id"]: a for a in card["agents"]}
        assert by_id["test-standard"]["capabilities"] == ["testing"]
        assert by_id["test-elevated"]["capabilities"] == ["testing", "code_implementation"]

    def test_card_omits_the_tool_list_entirely(self, default_client):
        card = default_client.get("/.well-known/agent.json").json()
        for entry in card["agents"]:
            assert "allowed_tools" not in entry, (
                f"agent card for {entry['id']} carries allowed_tools; the tool list "
                f"belongs on the authenticated listing, not on a no-auth endpoint"
            )

    def test_public_card_never_publishes_a_tool_name(self, default_client):
        """The regression that started this: capabilities WERE allowed_tools.

        Derived from the registry rather than hardcoded, so a newly added agent
        or a newly invented tool is covered without editing this test.
        """
        from src.agents import AGENT_REGISTRY

        card = default_client.get("/.well-known/agent.json").json()
        for entry in card["agents"]:
            spec = AGENT_REGISTRY[entry["id"]]
            leaked = set(entry["capabilities"]) & set(spec.allowed_tools)
            assert not leaked, (
                f"agent card for {entry['id']} publishes tool name(s) {sorted(leaked)} "
                f"as capabilities"
            )

    def test_capabilities_are_published_verbatim_and_in_order(self, default_client):
        """Callers match with `==` on list members, so no normalisation.

        A JavaScript client doing `capabilities.includes(filter)` and a vector
        store filter such as `match: {any: [filter]}` are both exact. Lower-casing, sorting or
        de-hyphenating here would break every caller silently.
        """
        card = default_client.get("/.well-known/agent.json").json()
        by_id = {a["id"]: a for a in card["agents"]}
        from src.agents import AGENT_REGISTRY

        for agent_id, entry in by_id.items():
            assert entry["capabilities"] == AGENT_REGISTRY[agent_id].capabilities


class TestAuthenticatedListing:
    """`GET /api/v1/agents` — the tool list is still available, behind a key."""

    def test_listing_publishes_both_vocabularies(self, default_client):
        agents = default_client.get(
            "/api/v1/agents", headers={"X-API-Key": API_KEY}
        ).json()["agents"]
        by_id = {a["agent_id"]: a for a in agents}
        assert by_id["test-standard"]["allowed_tools"] == ["Read"]
        assert by_id["test-standard"]["capabilities"] == ["testing"]

    def test_listing_requires_a_key(self, default_client):
        """Guards the premise of moving the tool list here."""
        assert default_client.get("/api/v1/agents").status_code in (401, 403)


class TestRegistryValidation:
    """A registry that would publish an unusable card must not load at all."""

    @pytest.fixture(autouse=True)
    def _restore_registry(self):
        """Leave `src.agents` bound to the shipped registry, not a tmp_path one.

        The env var is popped explicitly rather than relying on monkeypatch's
        teardown ordering relative to this fixture's.
        """
        yield
        os.environ.pop("A2A_REGISTRY_PATH", None)
        import src.agents

        importlib.reload(src.agents)

    BASE = """\
        version: "1.0.0"
        agents:
          - agent_id: a
            description: An agent.
            externally_callable: true
            trust_level: standard
            {field}
            allowed_tools: [Read]
    """

    def test_missing_capabilities_raises(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError, match="no 'capabilities' list"):
            _reload_agents_with(monkeypatch, tmp_path, self.BASE.format(field=""))

    def test_empty_capabilities_raises(self, monkeypatch, tmp_path):
        """An empty list matches NO filter, so it is a silent outage, not a default."""
        with pytest.raises(ValueError, match="empty or non-list"):
            _reload_agents_with(
                monkeypatch, tmp_path, self.BASE.format(field="capabilities: []")
            )

    def test_scalar_capabilities_raises(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError, match="empty or non-list"):
            _reload_agents_with(
                monkeypatch, tmp_path, self.BASE.format(field="capabilities: code_review")
            )

    def test_non_string_capability_raises(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError, match="non-string or blank"):
            _reload_agents_with(
                monkeypatch, tmp_path, self.BASE.format(field="capabilities: [7]")
            )

    def test_blank_capability_raises(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError, match="non-string or blank"):
            _reload_agents_with(
                monkeypatch, tmp_path, self.BASE.format(field='capabilities: ["  "]')
            )

    def test_duplicate_capability_raises(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError, match="twice"):
            _reload_agents_with(
                monkeypatch,
                tmp_path,
                self.BASE.format(field="capabilities: [testing, testing]"),
            )

    def test_capabilities_are_stripped(self, monkeypatch, tmp_path):
        agents = _reload_agents_with(
            monkeypatch, tmp_path, self.BASE.format(field='capabilities: [" testing "]')
        )
        assert agents.AGENT_REGISTRY["a"].capabilities == ["testing"]

    def test_hidden_agents_need_no_capabilities(self, monkeypatch, tmp_path):
        """`externally_callable: false` is skipped BEFORE validation.

        A hidden entry is never published, so requiring capabilities from it
        would make the allowlist harder to use for no benefit. The shipped test
        fixture relies on this: `test-hidden` declares none.
        """
        agents = _reload_agents_with(
            monkeypatch,
            tmp_path,
            """\
            version: "1.0.0"
            agents:
              - agent_id: visible
                description: Published.
                externally_callable: true
                trust_level: standard
                capabilities: [testing]
                allowed_tools: [Read]
              - agent_id: hidden
                description: Never published, declares no capabilities.
                externally_callable: false
                trust_level: standard
                allowed_tools: []
            """,
        )
        assert set(agents.AGENT_REGISTRY) == {"visible"}


class TestTrustLevelValidation:
    """`trust_level` must be exactly `standard` or `elevated`, or the registry fails to load.

    Enforcement compares against the exact string "elevated", so any other
    spelling (`Elevated`, `elevated `, `admin`) used to load and then be treated
    as standard: a write-capable agent became reachable with a standard key.
    """

    @pytest.fixture(autouse=True)
    def _restore_registry(self):
        yield
        os.environ.pop("A2A_REGISTRY_PATH", None)
        import src.agents

        importlib.reload(src.agents)

    BASE = """\
        version: "1.0.0"
        agents:
          - agent_id: a
            description: An agent.
            externally_callable: true
            {field}
            capabilities: [testing]
            allowed_tools: [Read, Write]
    """

    @pytest.mark.parametrize(
        "value",
        ["Elevated", "ELEVATED", "'elevated '", "admin", "''", "null", "1", "[elevated]"],
    )
    def test_unknown_trust_level_fails_to_load(self, monkeypatch, tmp_path, value):
        with pytest.raises(ValueError, match="trust_level"):
            _reload_agents_with(
                monkeypatch, tmp_path, self.BASE.format(field=f"trust_level: {value}")
            )

    @pytest.mark.parametrize("value", ["standard", "elevated"])
    def test_known_trust_levels_load(self, monkeypatch, tmp_path, value):
        agents = _reload_agents_with(
            monkeypatch, tmp_path, self.BASE.format(field=f"trust_level: {value}")
        )
        assert agents.AGENT_REGISTRY["a"].trust_level == value

    def test_absent_trust_level_defaults_to_standard(self, monkeypatch, tmp_path):
        agents = _reload_agents_with(monkeypatch, tmp_path, self.BASE.format(field=""))
        assert agents.AGENT_REGISTRY["a"].trust_level == "standard"


class TestExternallyCallableValidation:
    """`externally_callable` must be a real YAML boolean, or the registry fails to load.

    It used to be read by truthiness, so a quoted `"false"` (or `"no"`, `"0"`)
    loaded the agent as callable: an agent the operator meant to hide was
    published on the agent card and answered to any key.
    """

    @pytest.fixture(autouse=True)
    def _restore_registry(self):
        yield
        os.environ.pop("A2A_REGISTRY_PATH", None)
        import src.agents

        importlib.reload(src.agents)

    BASE = """\
        version: "1.0.0"
        agents:
          - agent_id: a
            description: An agent.
            {field}
            trust_level: standard
            capabilities: [testing]
            allowed_tools: [Read]
    """

    @pytest.mark.parametrize(
        "value",
        ['"false"', '"False"', '"no"', '"0"', '""', "0", "1", '"true"', "null", "[false]"],
    )
    def test_non_boolean_fails_to_load_naming_the_agent(self, monkeypatch, tmp_path, value):
        with pytest.raises(ValueError, match=r"agent 'a' .*externally_callable"):
            _reload_agents_with(
                monkeypatch,
                tmp_path,
                self.BASE.format(field=f"externally_callable: {value}"),
            )

    @pytest.mark.parametrize("value", ["false", "False", "FALSE"])
    def test_yaml_false_hides_the_agent(self, monkeypatch, tmp_path, value):
        agents = _reload_agents_with(
            monkeypatch, tmp_path, self.BASE.format(field=f"externally_callable: {value}")
        )
        assert "a" not in agents.AGENT_REGISTRY

    @pytest.mark.parametrize("value", ["true", "True"])
    def test_yaml_true_publishes_the_agent(self, monkeypatch, tmp_path, value):
        agents = _reload_agents_with(
            monkeypatch, tmp_path, self.BASE.format(field=f"externally_callable: {value}")
        )
        assert agents.AGENT_REGISTRY["a"].externally_callable is True

    def test_absent_defaults_to_callable(self, monkeypatch, tmp_path):
        agents = _reload_agents_with(monkeypatch, tmp_path, self.BASE.format(field=""))
        assert agents.AGENT_REGISTRY["a"].externally_callable is True
