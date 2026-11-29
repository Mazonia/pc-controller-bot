"""Test isolation: strong throw-away fleet secret, never the developer's real one."""
import os
import sys
from pathlib import Path

os.environ["FLEET_SECRET"] = "test-fleet-secret-for-unit-tests-only-0123"
os.environ["AGENT_SECRET"] = ""
os.environ.setdefault("ALLOW_INSECURE_DEFAULT_SECRET", "")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def signed_client(app, secret=None):
    """Starlette TestClient that HMAC-signs every request like the real bot does."""
    from fastapi.testclient import TestClient
    from fleet_relay import sign_lan_request

    client = TestClient(app)

    def _sign(request):
        sec = secret
        if sec is None:
            import agent
            sec = agent.AGENT_SECRET or agent.FLEET_SECRET
        body = request.read()
        request.headers.update(sign_lan_request(sec, request.method, request.url.raw_path, body))

    client.event_hooks = {"request": [_sign], "response": []}
    return client
