"""Agent registry loaded from registry/capabilities.yaml.

YAML is the source of truth — adding/removing an agent means editing the YAML
and bouncing the gateway, NOT editing this file. Point A2A_REGISTRY_PATH at a
different file to load your own registry.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from .log_safety import get_logger

# One-line records: see src/log_safety.py.
logger = get_logger(__name__)


@dataclass
class AgentSpec:
    """Capability spec for a conductor agent.

    ``capabilities`` and ``allowed_tools`` are different vocabularies and are
    published on different surfaces. ``capabilities`` says what the agent DOES
    (task types: ``code_review``, ``threat_modeling``) and is what external
    callers match against; ``allowed_tools`` says what it reaches for (``Read``,
    ``Bash``) and is advisory runtime metadata. Conflating them is the defect
    this field exists to prevent.
    """

    agent_id: str
    description: str
    capabilities: List[str] = field(default_factory=list)
    allowed_tools: List[str] = field(default_factory=list)
    max_tokens: int = 16384
    externally_callable: bool = True
    trust_level: str = "standard"  # standard | elevated
    # Data classification of what this agent handles; the resource
    # classification AAB evaluates for invokes of it (src/authz.py).
    classification: Optional[str] = None


def _registry_path() -> Path:
    override = os.environ.get("A2A_REGISTRY_PATH")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "registry" / "capabilities.yaml"


def _parse_capabilities(entry: dict, path: Path) -> List[str]:
    """Read and validate one entry's ``capabilities`` list.

    Required and non-empty for every externally callable agent, because an
    empty list is not a neutral default here: callers filter discovery with an
    EXACT string match against this list, so an agent that publishes ``[]``
    silently matches no filter and is undiscoverable. Failing at startup makes
    the operator fix the registry; accepting ``[]`` would reintroduce the
    silent-miss bug this field was added to remove.

    Entries are compared verbatim by the caller, so they are validated as
    non-empty strings and rejected if duplicated within one entry.
    """
    agent_id = entry.get("agent_id", "<missing agent_id>")
    raw = entry.get("capabilities")

    if raw is None:
        raise ValueError(
            f"agent '{agent_id}' in {path} has no 'capabilities' list. Declare the "
            f"task types it serves, e.g. capabilities: [code_review, testing]. "
            f"This is NOT the tool list — 'allowed_tools' stays separate."
        )
    if not isinstance(raw, list) or not raw:
        raise ValueError(
            f"agent '{agent_id}' in {path} has an empty or non-list 'capabilities'. "
            f"Callers match this list with an exact string comparison, so an empty "
            f"list makes the agent undiscoverable rather than unfiltered."
        )

    capabilities: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"agent '{agent_id}' in {path} has a non-string or blank capability "
                f"({item!r}); capabilities are matched verbatim and must be plain strings."
            )
        capability = item.strip()
        if capability in capabilities:
            raise ValueError(
                f"agent '{agent_id}' in {path} lists capability '{capability}' twice."
            )
        capabilities.append(capability)
    return capabilities


TRUST_LEVELS = ("standard", "elevated")


def _parse_trust_level(entry: dict, path: Path) -> str:
    """Read and validate one entry's ``trust_level``. Absent means standard.

    Enforcement compares against the exact string ``"elevated"``, so a value
    outside :data:`TRUST_LEVELS` (``Elevated``, ``elevated ``, ``admin``) would
    otherwise load and be treated as standard: an agent meant to need an
    elevated key would answer to any key. Fail at startup instead.
    """
    agent_id = entry.get("agent_id", "<missing agent_id>")
    value = entry.get("trust_level", "standard")
    if not isinstance(value, str) or value not in TRUST_LEVELS:
        raise ValueError(
            f"agent '{agent_id}' in {path} has trust_level {value!r}; it must be "
            f"exactly one of {', '.join(TRUST_LEVELS)} (lower case, no spaces)."
        )
    return value


def _parse_externally_callable(entry: dict, path: Path) -> bool:
    """Read and validate one entry's ``externally_callable``. Absent means True.

    Only a real YAML boolean is accepted. Read by truthiness, a quoted
    ``"false"`` (or ``"no"``, ``"0"``) would load the agent as callable: an
    agent the operator meant to hide would be published and answer to any
    key. Fail at startup instead, as for ``trust_level``.
    """
    agent_id = entry.get("agent_id", "<missing agent_id>")
    value = entry.get("externally_callable", True)
    if not isinstance(value, bool):
        raise ValueError(
            f"agent '{agent_id}' in {path} has externally_callable {value!r}; it must "
            "be a YAML boolean, true or false, without quotes."
        )
    return value


def _parse_classification(entry: dict, path: Path) -> Optional[str]:
    """Read one entry's optional ``classification``: a plain lower-case label."""
    agent_id = entry.get("agent_id", "<missing agent_id>")
    value = entry.get("classification")
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 64 or value != value.strip().lower():
        raise ValueError(
            f"agent '{agent_id}' in {path} has classification {value!r}; it must be a "
            "lower-case label from the AAB policy's classification_levels."
        )
    return value


def _load_yaml_registry() -> Dict[str, AgentSpec]:
    path = _registry_path()
    if not path.exists():
        raise FileNotFoundError(
            f"capabilities.yaml not found at {path}; gateway cannot start without an agent registry"
        )
    with path.open("r") as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict) or "agents" not in doc:
        raise ValueError(f"capabilities.yaml missing 'agents' list (path={path})")
    registry: Dict[str, AgentSpec] = {}
    for entry in doc["agents"]:
        if not _parse_externally_callable(entry, path):
            continue
        spec = AgentSpec(
            agent_id=entry["agent_id"],
            description=entry["description"],
            capabilities=_parse_capabilities(entry, path),
            allowed_tools=list(entry.get("allowed_tools", [])),
            max_tokens=int(entry.get("max_tokens", 16384)),
            externally_callable=True,
            trust_level=_parse_trust_level(entry, path),
            classification=_parse_classification(entry, path),
        )
        registry[spec.agent_id] = spec
    logger.info("Loaded %d agents from %s", len(registry), path)
    return registry


AGENT_REGISTRY: Dict[str, AgentSpec] = _load_yaml_registry()


def get_agent(agent_id: str) -> Optional[AgentSpec]:
    """Look up an agent by ID."""
    return AGENT_REGISTRY.get(agent_id)


def list_agents() -> list[dict]:
    """Return all agents as serializable dicts."""
    return [
        {
            "agent_id": a.agent_id,
            "description": a.description,
            "capabilities": a.capabilities,
            "allowed_tools": a.allowed_tools,
            "max_tokens": a.max_tokens,
            "trust_level": a.trust_level,
            "externally_callable": a.externally_callable,
        }
        for a in AGENT_REGISTRY.values()
    ]
