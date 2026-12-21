"""Test isolation: strong throw-away fleet secret, never the developer's real one."""
import os
import sys
from pathlib import Path

os.environ["FLEET_SECRET"] = "test-fleet-secret-for-unit-tests-only-0123"
os.environ["AGENT_SECRET"] = ""
os.environ["PC_KEY"] = ""  # a real per-PC key in agent.env would override the test secret
os.environ.setdefault("ALLOW_INSECURE_DEFAULT_SECRET", "")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "real_location: run the real location code (with mocked I/O)")


@pytest.fixture(autouse=True)
def _no_real_device_location(request, monkeypatch):
    """Tests must never query the machine's real position (slow, and it would send it to online services)."""
    if "real_location" in request.keywords:
        return
    from system_controller import SystemController
    monkeypatch.setattr(SystemController, "get_windows_location",
                        staticmethod(lambda wait_sec=12: {"ok": False, "error": "disabled in tests"}))
    monkeypatch.setattr(SystemController, "query_wifi_scan_location", staticmethod(lambda wifi: None))
    monkeypatch.setattr(SystemController, "reverse_geocode", staticmethod(lambda lat, lon: {}))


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
