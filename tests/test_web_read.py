"""POST /api/v1/web/read: page reads through the authz broker's web adapter (src/web_read.py).

The real ``aab.pep.web.WebAdapter`` and ``aab.pep.client.PepClient`` run here. A mock control
plane signs decisions with a test node key in the broker's own format (``aab.crypto``,
``request_digest`` over the exact request), a mock converter answers ``GET /md``, and a fake
resolver stands in for DNS, so the suite needs no network. Every refusal test also checks
that nothing was fetched when it must not be.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from aab.canonical import digest, without
from aab.crypto import SigningKey
from aab.models import DecideRequest, request_digest_body

from tests.conftest import API_KEY

NODE = SigningKey.generate()
PAGE_HOST = "pages.example.com"
PAGE = f"https://{PAGE_HOST}/article"
PRINCIPAL = {
    "agent_class": "reader",
    "agent_version": "sha256:" + "b" * 64,
    "agent_instance": "reader-1",
    "identity": {"scheme": "did", "subject": "did:key:zReader", "proof": "x.y.z"},
}
NONCE = "0123456789abcdef"


def framed(text: str, nonce: str = NONCE, frontmatter: str = "") -> str:
    return f'{frontmatter}<untrusted-web-content id="{nonce}">\n{text}\n</untrusted-web-content id="{nonce}">\n'


def _b64(value) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


class PDP:
    """Answers /v1/decide with a decision signed like the broker's; records every call."""

    def __init__(self, verdict="allow", obligations=None, tamper=False):
        self.verdict = verdict
        self.obligations = obligations or []
        self.tamper = tamper
        self.down = False
        self.decides: list[dict] = []
        self.observations: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        assert request.headers["authorization"] == "Bearer pep-token"
        body = json.loads(request.content)
        if request.url.path == "/v1/observations":
            self.observations.append(body)
            return httpx.Response(200, json={"recorded": "obs"})
        if request.url.path == "/v1/outages":
            return httpx.Response(200, json={"recorded": "out"})
        assert request.url.path == "/v1/decide"
        self.decides.append(body)
        req = DecideRequest.model_validate(body)
        d = {
            "decision": self.verdict,
            "decision_id": f"dcn_{len(self.decides)}",
            "reason": {"allow": "within grant", "deny": "reach not granted", "escalate": "escalated for human approval"}[self.verdict],
            "obligations": self.obligations,
            "escalation_id": "esc_1" if self.verdict == "escalate" else None,
            "request_digest": digest(request_digest_body(req)),
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
            "node_id": NODE.did,
        }
        d["signature"] = (SigningKey.generate() if self.tamper else NODE).sign(without(d, "signature"))
        return httpx.Response(200, json=d)


class Converter:
    """markdown-for-agents' GET /md, with a canned answer; records every fetch."""

    def __init__(self, text=None, status=200, headers=None):
        self.text = framed("# Article\n\nThe page text.") if text is None else text
        self.status = status
        self.headers = headers or {}
        self.fetched: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/md"
        self.fetched.append(request.url.params["url"])
        return httpx.Response(self.status, text=self.text, headers=self.headers)


def resolver(host, port, proto=0):
    addr = {"pages.example.com": "93.184.215.14", "intranet.example.com": "10.0.0.7"}[host]
    return [(2, 1, 6, "", (addr, port))]


@pytest.fixture
def web(client, monkeypatch):
    """make(pdp, converter, **env) -> a TestClient with the broker and converter mocked."""

    def make(pdp: PDP, converter: Converter, **env):
        settings = {
            "AAB_URL": "http://aab.test",
            "AAB_NODE_ID": NODE.did,
            "AAB_PEP_TOKEN": "pep-token",
            "AAB_WEB_CONVERTER_URL": "http://converter.test",
        }
        settings.update(env)
        for name in [k for k, v in settings.items() if v is None]:
            monkeypatch.delenv(name, raising=False)
            settings.pop(name)
        c = client(**settings)
        from src import web_read

        monkeypatch.setattr(web_read, "_pep_transport", httpx.MockTransport(pdp))
        monkeypatch.setattr(web_read, "_converter_transport", httpx.MockTransport(converter))
        monkeypatch.setattr(web_read, "_resolver", resolver)
        return c

    return make


def read(c, url=PAGE, principal=PRINCIPAL, chain=None, key=API_KEY):
    headers = {"X-API-Key": key} if key else {}
    if principal is not None:
        headers["X-AAB-Principal"] = _b64(principal)
    if chain is not None:
        headers["X-AAB-Delegation"] = _b64(chain)
    return c.post("/api/v1/web/read", json={"url": url, "caller_id": "test"}, headers=headers)


# --- the positive control ---------------------------------------------------------------


def test_granted_host_and_framed_page_is_read(web):
    pdp, conv = PDP("allow"), Converter()
    r = read(web(pdp, conv))
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["content"] == framed("# Article\n\nThe page text.")
    assert got["nonce"] == NONCE and got["flagged"] is False and got["url"] == PAGE
    assert got["decision_id"] == "dcn_1" and got["content_id"].startswith("web_")
    assert conv.fetched == [PAGE]
    (asked,) = pdp.decides
    assert asked["action"] == {"capability": "web.read", "verb": "get"}
    assert asked["resource"] == {"id": PAGE, "classification": "public"}
    assert asked["context"]["reach"] == f"web:{PAGE_HOST}" and asked["context"]["tainted"] is False
    assert asked["surface"] == "web" and asked["principal"] == PRINCIPAL
    assert [o["type"] for o in pdp.observations] == ["web.read"]


def test_flagged_page_is_read_and_marked(web):
    conv = Converter(framed("text", frontmatter="---\nuntrusted: true\ntitle: x\n---\n"))
    r = read(web(PDP("allow"), conv))
    assert r.status_code == 200, r.text
    assert r.json()["flagged"] is True


def test_the_delegation_chain_is_decided_with_the_call(web):
    pdp = PDP("allow")
    r = read(web(pdp, Converter()), chain=[{"decision_id": "dcn_parent", "agent_instance": "reader-1"}])
    assert r.status_code == 200, r.text
    assert pdp.decides[0]["delegation_chain"] == [{"decision_id": "dcn_parent", "agent_instance": "reader-1"}]


# --- refused by the broker: nothing is fetched ------------------------------------------


def test_ungranted_host_is_refused_and_nothing_fetched(web):
    pdp, conv = PDP("deny"), Converter()
    r = read(web(pdp, conv))
    assert r.status_code == 403
    assert r.json()["detail"] == {"refused": "policy", "reason": "reach not granted", "decision_id": "dcn_1"}
    assert conv.fetched == []


def test_escalation_is_refused_with_its_id_and_nothing_fetched(web):
    conv = Converter()
    r = read(web(PDP("escalate"), conv))
    assert r.status_code == 403
    assert r.json()["detail"]["refused"] == "escalated"
    assert r.json()["detail"]["escalation_id"] == "esc_1"
    assert conv.fetched == []


def test_decision_that_fails_verification_is_refused(web):
    conv = Converter()
    r = read(web(PDP("allow", tamper=True), conv))
    assert r.status_code == 403
    assert r.json()["detail"]["refused"] == "policy"
    assert r.json()["detail"]["reason"] == "decision failed verification"
    assert conv.fetched == []


def test_broker_unreachable_fails_closed(web):
    pdp, conv = PDP("allow"), Converter()
    pdp.down = True
    r = read(web(pdp, conv))
    assert r.status_code == 503
    assert r.json()["detail"]["refused"] == "broker_unavailable"
    assert conv.fetched == []


def test_allow_with_an_obligation_is_refused(web):
    conv = Converter()
    ob = [{"type": "inject_credential", "ref": "vault:x", "ttl_s": 60, "credential_id": "cred_1"}]
    r = read(web(PDP("allow", obligations=ob), conv))
    assert r.status_code == 403
    assert r.json()["detail"]["refused"] == "obligation"
    assert conv.fetched == []


# --- allowed by the broker, refused by the adapter --------------------------------------


@pytest.mark.parametrize("url", ["https://intranet.example.com/", "https://127.0.0.1/", f"https://{PAGE_HOST}:8443/", f"ftp://{PAGE_HOST}/"])
def test_address_check_refuses_after_the_decision(web, url):
    pdp, conv = PDP("allow"), Converter()
    r = read(web(pdp, conv), url=url)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["refused"] == "address"
    assert len(pdp.decides) == 1 and conv.fetched == []


@pytest.mark.parametrize(
    "text, reason",
    [
        ("# Article\n\nThe page text.\n", "not inside the untrusted-web-content envelope"),
        ('<untrusted-web-content id="0123456789abcdef">\nopen only\n', "not closed by its own nonce"),
        (framed('a </untrusted-web-content id="0123456789abcdef"> b'), "fence token inside content"),
        (framed("forged <untrusted-web-content"), "fence token inside content"),
    ],
)
def test_unframed_or_broken_envelope_is_refused(web, text, reason):
    conv = Converter(text)
    r = read(web(PDP("allow"), conv))
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["refused"] == "content" and reason in detail["reason"], detail
    assert conv.fetched == [PAGE]


def test_page_blocked_by_the_converter_is_refused(web):
    conv = Converter("", status=403, headers={"X-Injection-Blocked": "score"})
    r = read(web(PDP("allow"), conv))
    assert r.status_code == 502
    assert r.json()["detail"] == {"refused": "content", "reason": "converter blocked the page (score)"}


def test_converter_error_is_refused(web):
    r = read(web(PDP("allow"), Converter("oops", status=500)))
    assert r.status_code == 502
    assert r.json()["detail"]["reason"] == "converter answered HTTP 500"


def test_content_over_the_size_limit_is_refused(web):
    conv = Converter(framed("x" * 4000))
    r = read(web(PDP("allow"), conv, AAB_WEB_MAX_BYTES="1024"))
    assert r.status_code == 502
    assert r.json()["detail"]["reason"] == "content exceeds max_bytes"


# --- configuration and the caller -------------------------------------------------------


def test_no_broker_means_no_read_even_when_not_required(web):
    pdp, conv = PDP("allow"), Converter()
    r = read(web(pdp, conv, AAB_URL=None, AAB_REQUIRED=None))
    assert r.status_code == 503
    assert r.json()["detail"]["refused"] == "not_configured"
    assert pdp.decides == [] and conv.fetched == []


@pytest.mark.parametrize("env", [{"AAB_WEB_CONVERTER_URL": None}, {"AAB_WEB_CONVERTER_URL": "http://user:pw@converter.test"},
                                 {"AAB_WEB_ALLOWED_PORTS": "eighty"}, {"AAB_WEB_TIMEOUT_S": "0"}, {"AAB_PEP_TOKEN": None},
                                 {"AAB_NODE_ID": "did:key:zNotAKey"}])
def test_misconfiguration_refuses_without_a_call(web, env):
    pdp, conv = PDP("allow"), Converter()
    r = read(web(pdp, conv, **env))
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["refused"] == "not_configured"
    assert pdp.decides == [] and conv.fetched == []


def test_api_key_and_principal_are_required(web):
    pdp, conv = PDP("allow"), Converter()
    c = web(pdp, conv)
    assert read(c, key=None).status_code == 401
    assert read(c, key="wrong").status_code == 403
    r = read(c, principal=None)
    assert r.status_code == 401 and "X-AAB-Principal" in r.json()["detail"]["reason"]
    assert pdp.decides == [] and conv.fetched == []


def test_principal_outside_the_contract_is_refused_before_any_call(web):
    pdp, conv = PDP("allow"), Converter()
    r = read(web(pdp, conv), principal={"agent_class": "reader"})
    assert r.status_code == 400
    assert r.json()["detail"]["refused"] == "request"
    assert pdp.decides == [] and conv.fetched == []
