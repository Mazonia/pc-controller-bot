"""Precise tracking location and readable webcam / agent errors."""
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

import bot
import system_controller
from system_controller import SystemController


def _fake_ps(payload: dict):
    return MagicMock(stdout=json.dumps(payload) + "\n", returncode=0)


@pytest.mark.real_location
def test_windows_location_fix_parsed(monkeypatch):
    monkeypatch.setattr(system_controller, "IS_WINDOWS", True)
    with patch("subprocess.run", return_value=_fake_ps(
            {"status": "Ready", "permission": "Granted", "lat": 9.4034, "lon": -0.8424, "acc": 187.4})):
        res = SystemController.get_windows_location(wait_sec=1)
    assert res["ok"] and res["lat"] == 9.4034 and res["lon"] == -0.8424
    assert res["accuracy_m"] == 187 and res["source"] == "Windows Location Service"


@pytest.mark.real_location
def test_windows_location_off_gives_hint(monkeypatch):
    monkeypatch.setattr(system_controller, "IS_WINDOWS", True)
    with patch("subprocess.run", return_value=_fake_ps({"status": "Disabled", "permission": "Denied"})):
        res = SystemController.get_windows_location(wait_sec=1)
    assert not res["ok"] and res["location_off"]


def test_precise_location_prefers_windows_and_names_the_place(monkeypatch):
    monkeypatch.setattr(SystemController, "get_windows_location", staticmethod(
        lambda wait_sec=12: dict(SystemController._location_result(9.4, -0.85, 150, "Windows Location Service"), ok=True)))
    called = []
    monkeypatch.setattr(SystemController, "query_wifi_scan_location", staticmethod(lambda wifi: called.append(1)))
    monkeypatch.setattr(SystemController, "reverse_geocode", staticmethod(
        lambda lat, lon: {"town": "Tamale", "region": "Northern Region", "country": "Ghana"}))
    res = SystemController.get_precise_location({})
    assert res["ok"] and res["place"]["region"] == "Northern Region" and not called


def test_precise_location_falls_back_to_wifi_scan_with_hint(monkeypatch):
    monkeypatch.setattr(SystemController, "get_windows_location", staticmethod(
        lambda wait_sec=12: {"ok": False, "location_off": True, "error": "off"}))
    monkeypatch.setattr(SystemController, "query_wifi_scan_location", staticmethod(
        lambda wifi: SystemController._location_result(9.4, -0.85, 80, "Nearby Wi-Fi networks (4 seen)")))
    res = SystemController.get_precise_location({})
    assert res["ok"] and res["source"].startswith("Nearby Wi-Fi") and "Location" in res["hint"]


@pytest.mark.real_location
def test_wifi_scan_payload_uses_dbm_and_skips_nomap():
    wifi = {"bssid": "AA:BB:CC:DD:EE:01", "signal": "90%", "ssid": "Home",
            "visible_networks": [{"bssid": "aa:bb:cc:dd:ee:02", "signal": "40%", "ssid": "Shop"},
                                 {"bssid": "aa:bb:cc:dd:ee:03", "signal": "70%", "ssid": "Private_nomap"}]}
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"location": {"lat": 9.4, "lng": -0.85}, "accuracy": 42.0}
    with patch("httpx.post", return_value=resp) as post:
        res = SystemController.query_wifi_scan_location(wifi)
    sent = post.call_args.kwargs["json"]
    macs = {ap["macAddress"]: ap.get("signalStrength") for ap in sent["wifiAccessPoints"]}
    assert macs == {"aa:bb:cc:dd:ee:01": -55, "aa:bb:cc:dd:ee:02": -80}
    assert sent["considerIp"] is False
    assert res["lat"] == 9.4 and res["lon"] == -0.85 and res["accuracy_m"] == 42


def test_bot_shows_precise_place_not_ip_region():
    data = {
        "geo": {"lat": 6.1, "lon": -0.3, "city": "Koforidua", "region": "Eastern Region", "country": "Ghana"},
        "precise_geo": {"ok": True, "lat": 9.40341, "lon": -0.84242, "accuracy_m": 150,
                        "source": "Windows Location Service",
                        "place": {"town": "Tamale", "region": "Northern Region", "country": "Ghana"}},
    }
    text, lat, lon = bot.format_tracking_location(data)
    assert (lat, lon) == (9.40341, -0.84242)
    assert "Tamale, Northern Region, Ghana" in text and "± 150 m" in text
    assert "IP-based guess" in text


def test_bot_labels_ip_only_location_as_approximate():
    data = {"geo": {"lat": 6.1, "lon": -0.3, "city": "Koforidua", "region": "Eastern Region", "country": "Ghana"},
            "precise_geo": {"ok": False, "hint": SystemController.LOCATION_OFF_HINT}}
    text, lat, lon = bot.format_tracking_location(data)
    assert "approximate" in text and "Privacy &amp; security &gt; Location" in text
    assert (lat, lon) == (6.1, -0.3)


def test_agent_error_detail_reaches_the_user():
    r = httpx.Response(500, json={"detail": "Webcam failed: Windows does not detect any camera on this PC."},
                       request=httpx.Request("GET", "http://127.0.0.1:9010/webcam"))
    with pytest.raises(bot.AgentHTTPError) as exc:
        bot.raise_for_agent_status(r)
    assert "does not detect any camera" in str(exc.value) and exc.value.status_code == 500
    bot.raise_for_agent_status(httpx.Response(200, request=r.request))


def test_camera_diagnosis_reports_missing_device(monkeypatch):
    if not system_controller.IS_WINDOWS:
        pytest.skip("Windows-only diagnosis")
    monkeypatch.setattr(SystemController, "_registry_consent", staticmethod(lambda root, path: "Allow"))
    monkeypatch.setattr(SystemController, "count_cameras_windows", staticmethod(lambda: 0))
    assert "does not detect any camera" in SystemController.diagnose_camera_failure()
    monkeypatch.setattr(SystemController, "_registry_consent",
                        staticmethod(lambda root, path: "Deny" if path.endswith("NonPackaged") else "Allow"))
    assert "desktop apps" in SystemController.diagnose_camera_failure()
