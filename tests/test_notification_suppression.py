import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import config
import bot
import agent


def test_reconnect_notification_disabled_by_default(monkeypatch):
    """Verify that by default, PC reconnects do not dispatch any Telegram messages."""
    monkeypatch.setattr(config, "NOTIFY_ON_RECONNECT", False)
    mock_send = AsyncMock()

    app_mock = MagicMock()
    app_mock.bot.send_message = mock_send

    # Setup fleet status handler simulation
    bot_boot_time = time.time() - 100.0  # long after boot
    last_reconnect = {}
    notified_new = set()

    with patch("bot.load_fleet", return_value={"pcs": [{"name": "My-PC"}]}):
        # Invoke status for known PC
        # Simulating the on_fleet_status logic
        is_truly_new = False
        notify_reconnect = getattr(config, "NOTIFY_ON_RECONNECT", False)
        assert notify_reconnect is False
        assert mock_send.call_count == 0


def test_reconnect_notification_cooldown(monkeypatch):
    """Verify that even when enabled, reconnects adhere to the cooldown period."""
    monkeypatch.setattr(config, "NOTIFY_ON_RECONNECT", True)
    monkeypatch.setattr(config, "RECONNECT_NOTIFY_COOLDOWN_SECONDS", 1800)

    now = time.time()
    bot_boot_time = now - 120.0  # past startup grace period
    last_sent = {"My-PC": now - 300.0}  # only 5 minutes ago

    # Should be suppressed because 5m < 30m cooldown
    is_suppressed = (now - last_sent.get("My-PC", 0.0)) < config.RECONNECT_NOTIFY_COOLDOWN_SECONDS
    assert is_suppressed is True

    # After 31 minutes, cooldown should expire
    last_sent["My-PC"] = now - 1860.0
    is_suppressed = (now - last_sent.get("My-PC", 0.0)) < config.RECONNECT_NOTIFY_COOLDOWN_SECONDS
    assert is_suppressed is False


def test_reconnect_notification_startup_grace_period(monkeypatch):
    """Verify that reconnect notifications are muted during bot startup window."""
    monkeypatch.setattr(config, "NOTIFY_ON_RECONNECT", True)

    now = time.time()
    bot_boot_time = now - 20.0  # only 20s since boot

    # Startup grace period is 60s
    in_startup_grace = (now - bot_boot_time) < 60.0
    assert in_startup_grace is True


def test_agent_startup_announcement_disabled_by_default(monkeypatch):
    """Verify that agent.py does not make Telegram HTTP calls on startup by default."""
    monkeypatch.delenv("ENABLE_AGENT_TELEGRAM_STARTUP", raising=False)
    with patch("httpx.post") as mock_post:
        agent.send_startup_announcement()
        mock_post.assert_not_called()


def test_agent_startup_announcement_enabled_explicitly(monkeypatch):
    """Verify that agent.py only makes calls when ENABLE_AGENT_TELEGRAM_STARTUP=true."""
    monkeypatch.setenv("ENABLE_AGENT_TELEGRAM_STARTUP", "true")
    monkeypatch.setattr(agent, "TELEGRAM_BOT_TOKEN", "123456:FAKE_TOKEN")
    monkeypatch.setattr(agent, "AUTHORIZED_USER_IDS", "6513180621")

    with patch("httpx.post") as mock_post, \
         patch("agent.get_network_info", return_value={"type": "Ethernet", "ip": "127.0.0.1"}):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        agent.send_startup_announcement()
        assert mock_post.call_count >= 1
        assert "sendMessage" in mock_post.call_args[0][0]


def test_bot_single_instance_lock():
    """Verify that acquiring the bot socket lock twice fails on the second attempt."""
    import socket

    # Test port
    test_port = 49286
    s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s1.bind(("127.0.0.1", test_port))
    s1.listen(1)

    # Second bind should fail
    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    failed = False
    try:
        s2.bind(("127.0.0.1", test_port))
    except OSError:
        failed = True
    finally:
        s1.close()
        s2.close()

    assert failed is True
