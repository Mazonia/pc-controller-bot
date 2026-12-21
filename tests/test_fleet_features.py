"""Tests for per-PC keys, health alerts, scheduled actions, Wake-on-LAN and panic."""
import asyncio
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fleet_relay import (
    FleetAgentRelay,
    FleetCommanderRelay,
    FleetCrypto,
    derive_exchanged_pc_key,
    pc_key_commit_proof,
    x25519_keypair,
)
from health_monitor import HealthMonitor, network_fingerprint
import scheduler as sm

SHARED = "test-fleet-secret-for-unit-tests-only-0123"
FID = "a1b2c3d4e5f6"


# ═══════════════════════ per-PC keys ═══════════════════════

@pytest.fixture
def agent_env(tmp_path, monkeypatch):
    import agent
    env = tmp_path / "agent.env"
    env.write_text(f"PC_NAME=PC1\nFLEET_SECRET={SHARED}\nTELEGRAM_BOT_TOKEN=x\n", encoding="utf-8")
    monkeypatch.setattr(agent, "BASE_DIR", tmp_path)
    monkeypatch.setattr(agent, "PC_NAME", "PC1")
    monkeypatch.setattr(agent, "FLEET_SECRET", SHARED)
    monkeypatch.setattr(agent, "AGENT_SECRET", "")
    monkeypatch.setattr(agent, "PC_KEY", "")
    monkeypatch.setattr(agent, "FLEET_ID", "")
    monkeypatch.setattr(agent.threading, "Timer", lambda *a, **k: SimpleNamespace(start=lambda: None))
    agent._pending_key_exchange.clear()
    return agent, env


def test_key_exchange_never_sends_key_and_removes_shared_secret(agent_env):
    agent, env = agent_env
    priv, bot_pub = x25519_keypair()
    res = agent.pc_key_exchange(bot_pub, FID)
    assert res["ok"] and "agent_pub" in res
    key = derive_exchanged_pc_key(priv, res["agent_pub"], "PC1", FID)
    assert key not in json.dumps(res)  # only the public key crosses the wire
    assert agent.pc_key_commit("0" * 64)["ok"] is False  # wrong proof
    assert agent.pc_key_commit(pc_key_commit_proof(key))["ok"] is True
    text = env.read_text(encoding="utf-8")
    assert f"PC_KEY={key}" in text and f"FLEET_ID={FID}" in text
    assert "FLEET_SECRET" not in text and "TELEGRAM_BOT_TOKEN=x" in text
    assert agent.current_secret() == key and agent.FLEET_SECRET == ""
    assert agent.pc_key_commit(pc_key_commit_proof(key))["ok"] is False  # single use


def _hybrid(agent, tamper=False):
    from fleet_relay import mlkem_decapsulate, mlkem_keypair
    priv, bot_pub = x25519_keypair()
    kem_priv, kem_pub = mlkem_keypair()
    assert kem_pub, "ML-KEM must be available (cryptography >= 48)"
    res = agent.pc_key_exchange(bot_pub, FID, kem_pub)
    ct = res["kem_ct"]
    if tamper:
        ct = ("A" if ct[0] != "A" else "B") + ct[1:]
    key = derive_exchanged_pc_key(priv, res["agent_pub"], "PC1", FID, mlkem_decapsulate(kem_priv, ct),
                                  (bot_pub, res["agent_pub"], kem_pub, ct))
    return key, derive_exchanged_pc_key(priv, res["agent_pub"], "PC1", FID)


def test_hybrid_exchange_is_not_recoverable_from_x25519_alone(agent_env):
    agent, _ = agent_env
    key, x25519_only = _hybrid(agent)
    assert key != x25519_only  # breaking X25519 later does not reveal the key
    assert agent.pc_key_commit(pc_key_commit_proof(x25519_only))["ok"] is False
    assert agent.pc_key_commit(pc_key_commit_proof(key))["ok"] is True
    assert agent.PC_KEY == key


def test_hybrid_exchange_rejects_tampering(agent_env):
    agent, _ = agent_env
    key, _ = _hybrid(agent, tamper=True)
    assert agent.pc_key_commit(pc_key_commit_proof(key))["ok"] is False
    _, bot_pub = x25519_keypair()
    assert agent.pc_key_exchange(bot_pub, FID, "not-a-key")["ok"] is False


def test_key_commit_expires(agent_env):
    agent, _ = agent_env
    priv, bot_pub = x25519_keypair()
    res = agent.pc_key_exchange(bot_pub, FID)
    key = derive_exchanged_pc_key(priv, res["agent_pub"], "PC1", FID)
    agent._pending_key_exchange["expires"] = time.time() - 1
    assert agent.pc_key_commit(pc_key_commit_proof(key))["ok"] is False


def test_keyed_agent_refuses_legacy_rotation(agent_env):
    agent, _ = agent_env
    agent.PC_KEY = "k" * 43
    assert agent.rotate_fleet_secret("n" * 40)["ok"] is False


def _msg(relay, kind, pc, payload, key):
    return SimpleNamespace(topic=f"{relay.prefix}/{kind}/{pc}", payload=FleetCrypto(key, relay.fleet_id).encrypt(payload))


def test_commander_isolates_pcs_with_their_own_keys():
    ka, kb = "A" * 43, "B" * 43
    legacy_seen = []
    cr = FleetCommanderRelay(secret=SHARED, fleet_id=FID, pc_keys={"PCA": ka, "PCB": kb},
                             on_legacy_status=lambda n, d: legacy_seen.append(n))
    online = {"status": "online"}
    cr._on_message(None, None, _msg(cr, "status", "PCB", {**online, "pc_name": "PCB"}, ka))      # PC A impersonating B
    cr._on_message(None, None, _msg(cr, "status", "PCB", {**online, "pc_name": "PCB"}, SHARED))  # shared-secret holder
    assert "PCB" not in cr.pcs and legacy_seen == ["PCB"]
    cr._on_message(None, None, _msg(cr, "status", "PCB", {**online, "pc_name": "PCB"}, kb))
    assert cr.pcs["PCB"]["key_mode"] == "pc"
    # commands are encrypted with the target's own key only
    assert cr.crypto_for("PCA").decrypt(FleetCrypto(ka, FID).encrypt({"x": 1})) == {"x": 1}
    assert FleetCrypto(kb, FID).decrypt(cr.crypto_for("PCA").encrypt({"x": 1})) is None
    # unkeyed PCs still use the shared secret
    cr._on_message(None, None, _msg(cr, "status", "PCC", {**online, "pc_name": "PCC"}, SHARED))
    assert cr.pcs["PCC"]["key_mode"] == "shared"


def test_pending_key_confirmed_by_heartbeat():
    confirmed = []
    cr = FleetCommanderRelay(secret=SHARED, fleet_id=FID, on_key_confirmed=confirmed.append)
    new = "N" * 43
    cr.set_pending_pc_key("PC1", new)
    cr._on_message(None, None, _msg(cr, "status", "PC1", {"status": "online", "pc_name": "PC1"}, new))
    assert confirmed == ["PC1"] and cr.has_pc_key("PC1")


def test_agent_and_commander_agree_on_topics_with_pinned_fleet_id():
    agent_relay = FleetAgentRelay("PC1", "K" * 43, fleet_id=FID)
    cr = FleetCommanderRelay(secret=SHARED, fleet_id=FID)
    assert agent_relay.topic_status.startswith(cr.prefix + "/") and agent_relay.topic_cmd == f"{cr.prefix}/cmd/PC1"


@pytest.mark.parametrize("agent_kem,bot_kem,expected", [
    (True, True, "x25519+mlkem768"), (False, True, "x25519"), (True, False, "x25519")])
def test_bot_issue_pc_key_end_to_end(agent_env, tmp_path, monkeypatch, agent_kem, bot_kem, expected):
    """The bot's issue flow against the real agent handler, wired in-process instead of over MQTT."""
    import bot
    agent, _ = agent_env
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(json.dumps({"secret": SHARED, "pcs": [{"name": "PC1", "label": "PC1", "ip": "10.0.0.5"}]}))
    monkeypatch.setattr(bot, "FLEET_FILE", fleet_file)
    monkeypatch.setattr(bot, "ensure_host_pc_registered", lambda f: False)
    monkeypatch.setattr(bot.config, "BASE_DIR", tmp_path)

    relay = FleetCommanderRelay(secret=SHARED, on_key_confirmed=bot.on_pc_key_confirmed)
    relay.is_connected = True
    relay.pcs = {"PC1": {"status": "online", "last_seen": time.time()}}
    sent = []

    async def fake_send(pc, cmd, params=None, timeout=30.0, retries=1, use_legacy=False):
        crypto = relay.crypto_for(pc, use_legacy)
        sent.append((cmd, crypto.secret))
        return agent.handle_relay_command({"cmd": cmd, "params": params or {}})

    relay.send_command = fake_send
    monkeypatch.setattr(bot, "commander_relay", relay)

    if not agent_kem:  # agent PC with an older cryptography package
        monkeypatch.setattr(agent, "mlkem_keypair", lambda: (None, None))
    if not bot_kem:
        monkeypatch.setattr(bot, "mlkem_keypair", lambda: (None, None))

    status, msg = asyncio.run(bot.issue_pc_key("PC1"))
    assert status == "ok"
    assert ("not quantum-resistant" in msg) == (expected == "x25519")
    fleet = json.loads(fleet_file.read_text())
    rec = fleet["pcs"][0]
    assert rec["pc_key"] == agent.PC_KEY and "pending_pc_key" not in rec
    assert rec["key_exchange"] == expected and "pending_key_exchange" not in rec
    assert fleet["fleet_id"] == relay.fleet_id == agent.FLEET_ID
    assert [c for c, _ in sent] == ["pc_key_exchange", "pc_key_commit"]
    assert all(sec == SHARED for _, sec in sent)  # first issue goes over the shared channel...

    # ...a re-key goes over the PC's own key and replaces it
    sent.clear()
    old = rec["pc_key"]
    assert asyncio.run(bot.issue_pc_key("PC1"))[0] == "ok"
    assert all(sec == old for _, sec in sent)
    new = json.loads(fleet_file.read_text())["pcs"][0]["pc_key"]
    assert new != old and new == agent.PC_KEY
    assert bot.key_for_pc({"name": "PC1"}) == new


def test_issue_reports_old_agents(monkeypatch, tmp_path):
    import bot
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(json.dumps({"secret": SHARED, "fleet_id": FID, "pcs": [{"name": "Old", "ip": "10.0.0.9"}]}))
    monkeypatch.setattr(bot, "FLEET_FILE", fleet_file)
    monkeypatch.setattr(bot, "ensure_host_pc_registered", lambda f: False)
    relay = FleetCommanderRelay(secret=SHARED, fleet_id=FID)
    relay.is_connected = True
    relay.pcs = {"Old": {"status": "online", "last_seen": time.time()}}
    from fleet_relay import mark_outdated
    relay.send_command = AsyncMock(return_value=mark_outdated(
        {"ok": False, "error": "Unknown command: 'pc_key_exchange'"}, "Old", "pc_key_exchange"))
    monkeypatch.setattr(bot, "commander_relay", relay)
    status, msg = asyncio.run(bot.issue_pc_key("Old"))
    assert status == "error" and "/update" in msg


# ═══════════════════════ health alerts ═══════════════════════

def _st(**kw):
    base = {"status": "online", "last_seen": kw.pop("t"), "cpu": 10, "ram": 40, "disk": 50,
            "ip": "192.168.1.20", "network": "Wi-Fi (192.168.1.20)"}
    base.update(kw)
    return base


def test_offline_alert_only_after_seen_online_and_recovery(tmp_path):
    hm = HealthMonitor(tmp_path / "alerts.json")
    t0 = 1_000_000.0
    # PC that was already offline when the bot started: never alert
    assert hm.evaluate({"Old": {"status": "offline", "last_seen": t0 - 99999}}, now=t0) == []
    hm.evaluate({"PC": _st(t=t0)}, now=t0)
    assert hm.evaluate({"PC": _st(t=t0)}, now=t0 + 300) == []                  # 5 min silent
    alerts = hm.evaluate({"PC": _st(t=t0)}, now=t0 + 11 * 60)
    assert [a.kind for a in alerts] == ["offline"]
    assert hm.evaluate({"PC": _st(t=t0)}, now=t0 + 20 * 60) == []              # once only
    assert [a.kind for a in hm.evaluate({"PC": _st(t=t0 + 1300)}, now=t0 + 1300)] == ["recovered"]


def test_disk_alert_cooldown_and_rearm(tmp_path):
    hm = HealthMonitor(tmp_path / "alerts.json")
    t = 2_000_000.0
    assert [a.kind for a in hm.evaluate({"PC": _st(t=t, disk=93)}, now=t)] == ["disk"]
    assert hm.evaluate({"PC": _st(t=t + 60, disk=94)}, now=t + 60) == []        # cooldown
    hm.evaluate({"PC": _st(t=t + 120, disk=70)}, now=t + 120)                    # cleared -> re-armed
    assert [a.kind for a in hm.evaluate({"PC": _st(t=t + 180, disk=95)}, now=t + 180)] == ["disk"]


def test_cpu_alert_needs_sustained_load(tmp_path):
    hm = HealthMonitor(tmp_path / "alerts.json")
    t = 3_000_000.0
    fired = []
    for i in range(0, 6 * 60, 20):
        fired += hm.evaluate({"PC": _st(t=t + i, cpu=97)}, now=t + i)
    assert [a.kind for a in fired] == ["cpu"]
    hm2 = HealthMonitor(tmp_path / "a2.json")
    spiky = []
    for i in range(0, 6 * 60, 20):
        spiky += hm2.evaluate({"PC": _st(t=t + i, cpu=97 if i % 60 else 20)}, now=t + i)
    assert spiky == []


def test_unfamiliar_network_alert(tmp_path):
    hm = HealthMonitor(tmp_path / "alerts.json")
    t = 4_000_000.0
    assert hm.evaluate({"PC": _st(t=t)}, now=t) == []                                     # first network learned
    assert hm.evaluate({"PC": _st(t=t + 20, gateway_mac="AA:BB:CC:DD:EE:01")}, now=t + 20) == []  # first router learned
    assert hm.evaluate({"PC": _st(t=t + 40, gateway_mac="AA:BB:CC:DD:EE:01")}, now=t + 40) == []
    alerts = hm.evaluate({"PC": _st(t=t + 60, gateway_mac="11:22:33:44:55:66", network="Wi-Fi (10.0.0.4)",
                                    ip="10.0.0.4")}, now=t + 60)
    assert [a.kind for a in alerts] == ["network"]
    reloaded = HealthMonitor(tmp_path / "alerts.json")  # learned networks persist
    assert ["gw", "11:22:33:44:55:66"] in reloaded.known_networks["PC"]
    assert network_fingerprint({"ip": "127.0.0.1"}) is None


def test_alert_settings_validation(tmp_path):
    hm = HealthMonitor(tmp_path / "alerts.json")
    hm.set_value("disk", "85")
    assert HealthMonitor(tmp_path / "alerts.json").settings["disk_percent"] == 85
    with pytest.raises(ValueError):
        hm.set_value("disk", "200")
    with pytest.raises(ValueError):
        hm.set_value("bogus", "1")


# ═══════════════════════ scheduler ═══════════════════════

def test_parse_schedules():
    s = sm.parse_schedule(['"Kids', 'PC"', "23:00", "weekdays", "shutdown"])
    assert s == {"pc_ref": "Kids PC", "action": "shutdown", "kind": "daily", "time": "23:00", "days": [0, 1, 2, 3, 4]}
    s = sm.parse_schedule(["all", "every", "2h", "screenshot"])
    assert s["kind"] == "interval" and s["every_minutes"] == 120
    assert sm.parse_schedule(["this", "7:05", "mon,fri", "lock"])["days"] == [0, 4]
    for bad in (["all", "25:00", "lock"], ["all", "23:00", "explode"], ["all", "every", "1m", "lock"],
                ["all", "23:00", "someday", "lock"], ["all"]):
        with pytest.raises(ValueError):
            sm.parse_schedule(bad)


def test_next_run_weekdays_skips_weekend():
    fri_late = datetime(2026, 11, 27, 23, 30).astimezone()  # Friday
    nxt = sm.compute_next_run({"kind": "daily", "time": "23:00", "days": [0, 1, 2, 3, 4]}, fri_late)
    assert nxt.weekday() == 0 and (nxt.hour, nxt.minute) == (23, 0)


def test_take_due_runs_once_and_skips_stale(tmp_path):
    store = sm.ScheduleStore(tmp_path / "s.json")
    now = datetime(2026, 11, 25, 22, 59).astimezone()
    item = store.add({"pc": "*", "kind": "daily", "time": "23:00", "days": list(range(7)), "action": "lock",
                      "created_by": 1}, now)
    assert store.take_due(now) == []
    at = now + timedelta(minutes=1, seconds=10)
    assert [d["id"] for d in store.take_due(at)] == [item["id"]]
    assert store.take_due(at) == []  # advanced to tomorrow
    # bot was down for hours: tomorrow's slot is missed by > grace -> skipped, not run late
    much_later = at + timedelta(days=1, hours=3)
    assert store.take_due(much_later) == []
    assert sm.ScheduleStore(tmp_path / "s.json").get(item["id"])["next_run"] > much_later.timestamp()


def test_scheduled_action_stops_when_creator_loses_permission(monkeypatch):
    import bot
    monkeypatch.setattr(bot, "load_fleet", lambda: {"secret": SHARED, "pcs": [{"name": "PC1"}]})
    monkeypatch.setattr(bot.manager_auth, "is_authorized", lambda uid: True)
    monkeypatch.setattr(bot.manager_auth, "has_permission", lambda uid, p: False)
    monkeypatch.setattr(bot.manager_auth, "can_manage_pc", lambda uid, pc: True)
    agent = MagicMock(power_shutdown=AsyncMock(return_value={"ok": True}))
    b = MagicMock(send_message=AsyncMock())
    with patch("bot.make_agent", return_value=agent):
        asyncio.run(bot.run_scheduled_action(b, {"pc": "*", "action": "shutdown", "kind": "daily", "time": "23:00",
                                                 "days": [0], "created_by": 5, "chat_id": 5}))
    agent.power_shutdown.assert_not_called()
    assert "no longer has permission" in b.send_message.call_args.kwargs["text"]


# ═══════════════════════ Wake-on-LAN ═══════════════════════

def test_agent_magic_packet(monkeypatch):
    import agent
    sent = []

    class FakeSock:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def setsockopt(self, *a): pass
        def sendto(self, data, addr): sent.append((data, addr))

    monkeypatch.setattr(agent.socket, "socket", FakeSock)
    assert agent.send_wake_on_lan("aa-bb-cc-dd-ee-ff", "192.168.1.255")["ok"]
    data, _ = sent[0]
    assert data == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16
    assert {a for _, a in sent} >= {("255.255.255.255", 9), ("192.168.1.255", 9)}
    assert agent.send_wake_on_lan("not-a-mac")["ok"] is False
    sent.clear()
    agent.send_wake_on_lan("aabbccddeeff", "1.2.3.4; rm -rf /")
    assert all(a[0] != "1.2.3.4; rm -rf /" for _, a in sent)


def test_wake_prefers_helper_on_same_subnet(monkeypatch):
    import bot
    fleet = {"secret": SHARED, "pcs": [
        {"name": "Target", "mac": "AA:BB:CC:DD:EE:FF", "last_ip": "192.168.1.30", "broadcast": "192.168.1.255"},
        {"name": "Far", "last_ip": "10.0.0.2"},
        {"name": "Near", "last_ip": "192.168.1.40"},
    ]}
    monkeypatch.setattr(bot, "load_fleet", lambda: fleet)
    relay = MagicMock(is_connected=True)
    relay.get_pc_list.return_value = {"Far": {"status": "online"}, "Near": {"status": "online"}}
    relay.send_command = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(bot, "commander_relay", relay)
    ok, msg = asyncio.run(bot.wake_pc(fleet["pcs"][0]))
    assert ok and relay.send_command.call_args_list[0].args[:2] == ("Near", "wol")
    assert relay.send_command.call_count == 1
    ok, msg = asyncio.run(bot.wake_pc({"name": "NoMac"}))
    assert not ok and "MAC" in msg


def test_health_loop_remembers_mac_for_wake():
    import bot
    fleet = {"pcs": [{"name": "PC1"}]}
    assert bot.sync_network_details(fleet, {"PC1": {"mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.1.5", "broadcast": "192.168.1.255"}})
    assert fleet["pcs"][0] == {"name": "PC1", "mac": "AA:BB:CC:DD:EE:FF", "last_ip": "192.168.1.5", "broadcast": "192.168.1.255"}
    assert not bot.sync_network_details(fleet, {"PC1": {"mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.1.5"}})


# ═══════════════════════ panic ═══════════════════════

def test_panic_revokes_everyone_and_locks_online_pcs(tmp_path, monkeypatch):
    import bot
    from manager_auth import ManagerAuth
    engine = ManagerAuth(data_file=tmp_path / "m.json", audit_file=tmp_path / "a.json")
    tok = engine.create_invite(role="viewer")
    engine.add_pending_by_username("@someone")
    engine.claim_invite(tok, 111, "mgr")
    engine.create_invite(role="admin")
    monkeypatch.setattr(bot, "manager_auth", engine)
    monkeypatch.setattr(bot.config, "AUTHORIZED_USER_IDS", {999})
    bot.authenticated_sessions.update({111: time.time() + 999, 999: time.time() + 999})

    fleet = {"secret": SHARED, "pcs": [{"name": "On1"}, {"name": "Off1"}]}
    monkeypatch.setattr(bot, "load_fleet", lambda: fleet)
    relay = MagicMock(is_connected=True)
    relay.get_pc_list.return_value = {"On1": {"status": "online"}, "Off1": {"status": "offline"}}
    monkeypatch.setattr(bot, "commander_relay", relay)
    agent = MagicMock(cast_web_stop=AsyncMock(return_value={"ok": True}), power_lock=AsyncMock(return_value={"ok": True}))
    removed = []

    async def fake_remove(uid, b):
        removed.append(uid)

    update = MagicMock()
    update.effective_user.id, update.effective_user.username = 999, "owner"
    status_msg = MagicMock()
    with patch("bot.make_agent", return_value=agent) as make, \
         patch("bot._reply", AsyncMock(return_value=status_msg)), \
         patch("bot.safe_edit_text", new_callable=AsyncMock) as edit, \
         patch("bot.execute_remove_manager", fake_remove):
        asyncio.run(bot.execute_panic(update, MagicMock()))
    assert removed == [111] and engine.list_managers() == [] and engine.list_pending_invites() == []
    assert engine.data["pending_by_username"] == {} and bot.authenticated_sessions == {}
    assert [c.args[0]["name"] for c in make.call_args_list] == ["On1"]
    agent.power_lock.assert_awaited_once()
    agent.cast_web_stop.assert_awaited_once()
    assert "PANIC COMPLETE" in edit.call_args.args[1] and "Off1" in edit.call_args.args[1]
