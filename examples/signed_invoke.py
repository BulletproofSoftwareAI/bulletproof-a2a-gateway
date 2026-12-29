"""Invoke one agent through a gateway that enforces policy, with a freshly signed principal.

    API_KEY=... python examples/signed_invoke.py AGENT_KEY.pem AGENT_CLASS AGENT_ID "prompt" [GATEWAY_URL]

AGENT_KEY.pem is the calling agent's own key (``aab keygen``). The proof is a new one for
each call and lives 60 seconds. Exit status 0 when the gateway accepted the call.
"""

import os
import sys
import time

import httpx
from aab.crypto import SigningKey, jws_sign_eddsa
from aab.pep.a2a import encode_header


def principal(key, agent_class, instance="example-1", version="sha256:" + "0" * 64):
    now = int(time.time())
    claims = {"iss": key.did, "sub": key.did, "aud": "aab", "iat": now, "exp": now + 60, "agent_instance": instance}
    return {"agent_class": agent_class, "agent_version": version, "agent_instance": instance,
            "identity": {"scheme": "did", "subject": key.did, "proof": jws_sign_eddsa(key, claims)}}


def main(key_path, agent_class, agent_id, prompt, gateway="http://127.0.0.1:8100"):
    r = httpx.post(
        f"{gateway}/api/v1/agents/{agent_id}/invoke",
        json={"prompt": prompt, "caller_id": "example-1"},
        headers={"X-API-Key": os.environ["API_KEY"],
                 "X-AAB-Principal": encode_header(principal(SigningKey.load(key_path), agent_class))},
    )
    print(r.status_code, r.text)
    return 0 if r.status_code == 202 else 1


if __name__ == "__main__":
    if len(sys.argv) not in (5, 6):
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
