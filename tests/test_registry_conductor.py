"""The conductor registry: shape, addressing, trust, and URL round-tripping.

``registry/capabilities.conductor.yaml`` is a data artifact, so every claim it
makes is asserted here rather than trusted. The addressing form is
plugin-qualified (``conductor-dev:conductor-architect``), which puts a colon in
a URL path segment -- legal per RFC 3986, but proved by test rather than
assumed.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
import pytest
import yaml

from tests.conftest import API_KEY, ELEVATED_KEY

REPO_ROOT = Path(__file__).resolve().parent.parent
CONDUCTOR_REGISTRY = REPO_ROOT / "registry" / "capabilities.conductor.yaml"

EXPECTED_COUNT = 36
EXPECTED_DEV = 17
EXPECTED_KERNEL = 19

# Plugin-qualified: exactly one colon, plugin prefix mandatory.
AGENT_ID_RE = re.compile(r"^conductor-(dev|kernel):[a-z0-9][a-z0-9-]*$")

# Agents whose PURPOSE is mutation. Anything outside this set is "standard",
# including conductor-architect, which writes documents rather than code.
EXPECTED_ELEVATED = {
    "conductor-dev:conductor-builder",
    "conductor-dev:conductor-refactor",
    "conductor-dev:conductor-database",
    "conductor-dev:conductor-devops",
    "conductor-dev:conductor-project-setup",
    "conductor-kernel:recovery-engine",
    "conductor-kernel:secrets-lifecycle",
}

# The dead fork's registry carried three ids that do not exist in conductor-dev.
# They are real agents, but they live in conductor-kernel, unprefixed.
DEAD_FORK_MISATTRIBUTED = [
    ("conductor-dev:conductor-bug-find", "conductor-kernel:bug-find"),
    ("conductor-dev:conductor-research", "conductor-kernel:research"),
    ("conductor-dev:conductor-compliance", "conductor-kernel:compliance"),
]

# Bare ids from the older example registry. None may reappear here: they are
# not a live addressing form and would silently fail to resolve.
BARE_EXAMPLE_IDS = {
    "architect", "builder", "qa", "code-reviewer", "doc-gen", "bug-find",
    "refactor", "research", "database", "devops", "api-design", "api-docs",
    "compliance", "performance", "observability",
}


@pytest.fixture(scope="module")
def registry_doc() -> dict:
    assert CONDUCTOR_REGISTRY.exists(), f"{CONDUCTOR_REGISTRY} is missing"
    return yaml.safe_load(CONDUCTOR_REGISTRY.read_text())


@pytest.fixture(scope="module")
def entries(registry_doc) -> list[dict]:
    return registry_doc["agents"]


@pytest.fixture(scope="module")
def ids(entries) -> list[str]:
    return [e["agent_id"] for e in entries]


@pytest.fixture
def conductor_client(client):
    """A gateway loaded with the real conductor registry."""
    return client(A2A_REGISTRY_PATH=str(CONDUCTOR_REGISTRY))


class TestRegistryShape:
    def test_exactly_36_entries(self, entries):
        assert len(entries) == EXPECTED_COUNT

    def test_split_is_17_dev_and_19_kernel(self, ids):
        dev = [i for i in ids if i.startswith("conductor-dev:")]
        kernel = [i for i in ids if i.startswith("conductor-kernel:")]
        assert (len(dev), len(kernel)) == (EXPECTED_DEV, EXPECTED_KERNEL)
        # No third prefix sneaks in.
        assert len(dev) + len(kernel) == len(ids)

    def test_ids_are_unique(self, ids):
        assert len(set(ids)) == len(ids)

    def test_every_entry_is_externally_callable(self, entries):
        assert all(e["externally_callable"] is True for e in entries)

    def test_max_tokens_is_one_of_two_tiers(self, entries):
        assert {e["max_tokens"] for e in entries} <= {16384, 32768}


class TestAddressing:
    def test_every_id_is_plugin_qualified(self, ids):
        bad = [i for i in ids if not AGENT_ID_RE.match(i)]
        assert not bad, f"ids not matching {AGENT_ID_RE.pattern}: {bad}"

    def test_every_id_has_exactly_one_colon(self, ids):
        assert all(i.count(":") == 1 for i in ids)

    def test_no_bare_ids(self, ids):
        """A bare id is unaddressable; it must never reappear in this file."""
        assert not (set(ids) & BARE_EXAMPLE_IDS)

    def test_no_entry_lacks_a_plugin_prefix(self, ids):
        assert not [i for i in ids if ":" not in i]

    @pytest.mark.parametrize(
        "wrong_id,correct_id",
        DEAD_FORK_MISATTRIBUTED,
        ids=[w for w, _ in DEAD_FORK_MISATTRIBUTED],
    )
    def test_dead_fork_misattribution_is_not_repeated(self, ids, wrong_id, correct_id):
        """These three are kernel agents; the fork filed them under conductor-dev."""
        assert wrong_id not in ids, f"{wrong_id} does not exist; it is {correct_id}"
        assert correct_id in ids, f"{correct_id} is missing"

    def test_orchestrator_is_not_exposed(self, ids):
        """`conductor` holds Task and would fan out recursively on one invoke."""
        assert "conductor-dev:conductor" not in ids
        assert not [i for i in ids if i.split(":", 1)[1] == "conductor"]


class TestTrustAndTools:
    def test_elevated_set_is_exactly_the_seven(self, entries):
        elevated = {e["agent_id"] for e in entries if e["trust_level"] == "elevated"}
        assert elevated == EXPECTED_ELEVATED

    def test_trust_levels_are_known(self, entries):
        assert {e["trust_level"] for e in entries} == {"standard", "elevated"}

    def test_architect_stays_standard(self, entries):
        by_id = {e["agent_id"]: e for e in entries}
        assert by_id["conductor-dev:conductor-architect"]["trust_level"] == "standard"

    def test_ask_user_question_is_never_allowed(self, entries):
        """No operator exists on the gateway path; a prompt would hang to timeout."""
        offenders = [
            e["agent_id"] for e in entries if "AskUserQuestion" in e["allowed_tools"]
        ]
        assert not offenders, f"AskUserQuestion present on: {offenders}"

    def test_ask_user_question_absent_from_every_data_line(self):
        """Belt-and-braces on the raw text, ignoring the comment that explains
        the exclusion. Catches a reintroduction that a parser might tolerate."""
        offenders = [
            line
            for line in CONDUCTOR_REGISTRY.read_text().splitlines()
            if "AskUserQuestion" in line and not line.lstrip().startswith("#")
        ]
        assert not offenders, offenders

    def test_every_entry_declares_tools(self, entries):
        assert all(e["allowed_tools"] for e in entries)


class TestGatewayLoadsRegistry:
    def test_src_agents_loads_36(self, monkeypatch):
        import importlib

        monkeypatch.setenv("A2A_REGISTRY_PATH", str(CONDUCTOR_REGISTRY))
        import src.agents as agents

        importlib.reload(agents)
        try:
            assert len(agents.AGENT_REGISTRY) == EXPECTED_COUNT
            assert len(agents.list_agents()) == EXPECTED_COUNT
            assert agents.get_agent("conductor-kernel:ciso") is not None
        finally:
            monkeypatch.undo()
            importlib.reload(agents)

    def test_health_reports_36(self, conductor_client):
        assert conductor_client.get("/health").json()["agent_count"] == EXPECTED_COUNT

    def test_discovery_lists_36(self, conductor_client):
        body = conductor_client.get(
            "/api/v1/agents", headers={"X-API-Key": API_KEY}
        ).json()
        assert body["count"] == len(body["agents"]) == EXPECTED_COUNT

    def test_agent_card_lists_36(self, conductor_client):
        card = conductor_client.get("/.well-known/agent.json").json()
        assert len(card["agents"]) == EXPECTED_COUNT

    def test_elevated_trust_survives_loading(self, conductor_client):
        agents = conductor_client.get(
            "/api/v1/agents", headers={"X-API-Key": API_KEY}
        ).json()["agents"]
        elevated = {a["agent_id"] for a in agents if a["trust_level"] == "elevated"}
        assert elevated == EXPECTED_ELEVATED


class TestColonInUrlPath:
    """A colon is a legal pchar (RFC 3986 s3.3) -- proved, not assumed.

    If the colon were mangled anywhere in the stack -- client-side encoding,
    Starlette's path parsing, or the path converter -- the id would not match a
    registry key and the route would 404 instead of 202.
    """

    STANDARD_ID = "conductor-dev:conductor-architect"
    ELEVATED_ID = "conductor-dev:conductor-builder"

    def _invoke(self, client, agent_id, key=API_KEY):
        return client.post(
            f"/api/v1/agents/{agent_id}/invoke",
            json={"prompt": "ping", "caller_id": "colon-path-test"},
            headers={"X-API-Key": key},
        )

    def test_client_sends_a_literal_colon_on_the_wire(self):
        """httpx must not percent-encode the colon when building the path."""
        url = httpx.URL(f"http://testserver/api/v1/agents/{self.STANDARD_ID}/invoke")
        assert url.raw_path == (
            b"/api/v1/agents/conductor-dev:conductor-architect/invoke"
        )
        assert b"%3A" not in url.raw_path and b"%3a" not in url.raw_path

    def test_plugin_qualified_id_routes_to_202(self, conductor_client):
        r = self._invoke(conductor_client, self.STANDARD_ID)
        assert r.status_code == 202, r.text
        assert r.json()["job_id"]

    def test_id_round_trips_unmangled_through_the_job_record(self, conductor_client):
        """The id the gateway echoes back must be byte-identical to the one sent."""
        job_id = self._invoke(conductor_client, self.STANDARD_ID).json()["job_id"]
        job = conductor_client.get(
            f"/api/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY}
        ).json()
        assert job["agent_id"] == self.STANDARD_ID

    def test_percent_encoded_colon_resolves_identically(self, conductor_client):
        """%3A decodes to ':' before routing, so both spellings reach one agent."""
        encoded = self.STANDARD_ID.replace(":", "%3A")
        r = conductor_client.post(
            f"/api/v1/agents/{encoded}/invoke",
            json={"prompt": "ping", "caller_id": "colon-path-test-encoded"},
            headers={"X-API-Key": API_KEY},
        )
        assert r.status_code == 202, r.text
        job = conductor_client.get(
            f"/api/v1/jobs/{r.json()['job_id']}", headers={"X-API-Key": API_KEY}
        ).json()
        assert job["agent_id"] == self.STANDARD_ID

    def test_kernel_prefix_also_routes(self, conductor_client):
        assert self._invoke(conductor_client, "conductor-kernel:ciso").status_code == 202

    def test_trust_gate_still_applies_to_a_colon_bearing_id(self, conductor_client):
        """Routing the colon must not route around the elevated-trust check."""
        assert self._invoke(conductor_client, self.ELEVATED_ID).status_code == 403
        r = self._invoke(conductor_client, self.ELEVATED_ID, key=ELEVATED_KEY)
        assert r.status_code == 202

    def test_bare_id_is_404(self, conductor_client):
        """The old bare form must not resolve -- fail closed, not silently."""
        assert self._invoke(conductor_client, "architect").status_code == 404

    def test_orchestrator_is_not_invocable(self, conductor_client):
        assert self._invoke(conductor_client, "conductor-dev:conductor").status_code == 404


class TestRegistryMatchesPluginSource:
    """The registry is DERIVED data. Its tool lists must equal the canonical
    plugin frontmatter (``tools:`` key) minus AskUserQuestion, or the discovery
    document lies to external callers. Lists derived from an out-of-date copy
    of the plugin sources (one still using the older ``allowed-tools:`` key)
    drift silently; this test catches that.

    Point CONDUCTOR_DEV_AGENTS_DIR and CONDUCTOR_KERNEL_AGENTS_DIR at the
    ``agents/`` directories of local conductor-dev and conductor-kernel
    checkouts to enforce it; skipped when either is unset or missing (public CI).
    """

    PLUGIN_AGENT_DIR_VARS = {
        "conductor-dev": "CONDUCTOR_DEV_AGENTS_DIR",
        "conductor-kernel": "CONDUCTOR_KERNEL_AGENTS_DIR",
    }
    FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.S)

    @pytest.fixture(scope="class")
    @classmethod
    def canonical(cls):
        dirs = {
            plugin: Path(os.environ.get(var, ""))
            for plugin, var in cls.PLUGIN_AGENT_DIR_VARS.items()
        }
        if not all(os.environ.get(var) for var in cls.PLUGIN_AGENT_DIR_VARS.values()) or not all(
            d.is_dir() for d in dirs.values()
        ):
            pytest.skip(
                "set CONDUCTOR_DEV_AGENTS_DIR and CONDUCTOR_KERNEL_AGENTS_DIR to the plugin "
                "agents/ directories to run this check"
            )
        out = {}
        for plugin, d in dirs.items():
            for md in sorted(d.glob("*.md")):
                m = cls.FRONTMATTER_RE.match(md.read_text())
                assert m, f"{md} has no frontmatter"
                meta = yaml.safe_load(m.group(1))
                assert "allowed-tools" not in meta, (
                    f"{md} uses the harness-ignored allowed-tools: key"
                )
                tools = meta["tools"]
                if isinstance(tools, str):
                    tools = [t.strip() for t in tools.split(",")]
                out[f"{plugin}:{md.stem}"] = {
                    t for t in tools if t != "AskUserQuestion"
                }
        return out

    # mcp__<server>__<tool>: the server segment is deployment-specific (the
    # shipped registry uses example server names), so MCP tools are compared
    # by tool name only. Built-in tools (Read, Bash, ...) compare exactly.
    MCP_TOOL_RE = re.compile(r"^mcp__.+?__(?=[^_])")

    @classmethod
    def _server_agnostic(cls, tools):
        return {cls.MCP_TOOL_RE.sub("mcp__*__", t) for t in tools}

    def test_mcp_tool_comparison_ignores_only_the_server_name(self):
        same = self._server_agnostic(["mcp__memory__memory_recall"])
        assert same == self._server_agnostic(["mcp__some-memory-server__memory_recall"])
        assert same != self._server_agnostic(["mcp__memory__memory_store"])
        assert self._server_agnostic(["Read"]) == {"Read"}

    def test_every_registry_entry_matches_its_plugin_frontmatter(self, entries, canonical):
        drift = {}
        for e in entries:
            expected = canonical.get(e["agent_id"])
            assert expected is not None, f"{e['agent_id']} has no plugin source"
            expected = self._server_agnostic(expected)
            actual = self._server_agnostic(e["allowed_tools"])
            if actual != expected:
                drift[e["agent_id"]] = {
                    "missing": sorted(expected - actual),
                    "extra": sorted(actual - expected),
                }
        assert not drift, f"registry tool lists drifted from plugin source: {drift}"

    def test_only_the_orchestrator_is_absent(self, entries, canonical):
        registered = {e["agent_id"] for e in entries}
        assert set(canonical) - registered == {"conductor-dev:conductor"}
