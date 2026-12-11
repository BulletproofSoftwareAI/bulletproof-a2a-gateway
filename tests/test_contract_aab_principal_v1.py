"""Contract aab-principal-v1: the gateway as a forwarding PEP for X-AAB-Principal.

``tests/fixtures/aab-principal-v1/vectors.json`` is a verbatim copy of the
vectors bulletproof-authz-broker publishes in ``contracts/aab-principal-v1/``,
pinned below by the sha256 in the broker's ``SHA256SUMS``. To update, copy
the broker's new ``vectors.json`` and change ``VECTORS_SHA256`` in the same
commit.

The gateway decodes the header but leaves verification to the broker. So,
over the real invoke path (src/authz.py):

* a ``missing_header`` or ``malformed_header`` vector is refused at the
  gateway and never reaches ``/v1/decide``;
* every other vector is forwarded with exactly the principal the broker
  decodes. The gateway then acts on the broker's verdict: it runs the invoke
  when the identity is valid and refuses it when it is not.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.conftest import API_KEY
from tests.test_authz import MockPDP, aab  # noqa: F401  (aab is a fixture)

VECTORS_SHA256 = "4ad8796b6f0e88c0c83b2a5faa100412225d688d0ee2f9258263806f60f2dcc8"
RAW = (Path(__file__).parent / "fixtures" / "aab-principal-v1" / "vectors.json").read_bytes()
DOC = json.loads(RAW)
REFUSED_AT_PEP = {"missing_header", "malformed_header"}


def test_vendored_vectors_are_the_pinned_copy():
    assert hashlib.sha256(RAW).hexdigest() == VECTORS_SHA256
    assert DOC["contract"] == "aab-principal-v1"
    assert DOC["header"].lower() == "x-aab-principal"
    errors = {v["expect"].get("error") for v in DOC["vectors"]}
    assert REFUSED_AT_PEP <= errors, "the vectors must still exercise the gateway's own refusals"


def _invoke(c, header):
    headers = {"X-API-Key": API_KEY}
    if header is not None:
        headers["X-AAB-Principal"] = header
    return c.post("/api/v1/agents/test-standard/invoke", json={"prompt": "hi", "caller_id": "c1"}, headers=headers)


@pytest.mark.parametrize("vector", DOC["vectors"], ids=lambda v: v["id"])
def test_gateway_handles_vector(aab, vector):  # noqa: F811
    make, invoked = aab
    expect = vector["expect"]
    # Stand in for the broker: its verdict on this identity is the vector's.
    pdp = MockPDP("allow" if expect["valid"] else "deny")
    c = make(pdp)
    r = _invoke(c, vector["header"])

    if expect.get("error") in REFUSED_AT_PEP:
        assert r.status_code in (400, 401), r.text
        assert pdp.calls == [] and invoked == []
        return

    assert len(pdp.calls) == 1
    assert pdp.calls[0]["principal"] == vector["principal"], "the gateway must forward the principal unchanged"
    if expect["valid"]:
        assert r.status_code == 202, r.text
        assert [i["agent_id"] for i in invoked] == ["test-standard"]
    else:
        assert r.status_code == 403
        assert invoked == []
