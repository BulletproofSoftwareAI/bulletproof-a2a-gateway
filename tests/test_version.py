"""The release version has one source (src.__version__) and every surface reports it."""

from __future__ import annotations

import re

from tests.conftest import REPO_ROOT


def _declared() -> str:
    from src import __version__

    return __version__


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", _declared())


def test_health_reports_declared_version(default_client):
    assert default_client.get("/health").json()["version"] == _declared()


def test_agent_card_reports_declared_version(default_client):
    assert default_client.get("/.well-known/agent.json").json()["version"] == _declared()


def test_openapi_reports_declared_version(app_env):
    # The schema is generated in-process; it is not served over HTTP.
    assert app_env().app.openapi()["info"]["version"] == _declared()


def test_changelog_top_entry_is_declared_version():
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    first = re.search(r"^## (\d+\.\d+\.\d+)\b", text, re.MULTILINE)
    assert first is not None, "CHANGELOG.md has no '## <version>' entry"
    assert first.group(1) == _declared()


def test_how_to_use_response_examples_report_declared_version():
    """The /health and MCP initialize examples are copies of live responses.

    The MCP serverInfo example kept "1.0.0" after the code moved to
    __version__; pin every "version" in the guide's JSON examples.
    """
    text = (REPO_ROOT / "docs" / "HOW-TO-USE.md").read_text(encoding="utf-8")
    found = re.findall(r'"version":\s*"(\d+\.\d+\.\d+)"', text)
    assert len(found) >= 2, found  # health + serverInfo
    assert set(found) == {_declared()}, found
