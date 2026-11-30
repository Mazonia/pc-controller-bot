"""Compatibility updates for agents that predate OTA ("Unknown command: 'agent_update'")."""
import asyncio
import hashlib
import io
import socket
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

import legacy_updater as lu
from fleet_relay import mark_outdated


def _bundle(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _stage(tmp_path, files, chunk=40):
    base = tmp_path / "PCSentinel"
    (base / "downloads").mkdir(parents=True)
    (base / "agent.py").write_text("OLD = True\n")
    blob = _bundle(files)
    parts = [blob[i:i + chunk] for i in range(0, len(blob), chunk)]
    for i, p in enumerate(parts):
        (base / "downloads" / f"{lu.PART_PREFIX}{i:03d}").write_bytes(p)
    return base, len(parts), hashlib.sha256(blob).hexdigest()


@pytest.fixture
def listening_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    yield s.getsockname()[1]
    s.close()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(lu.time, "sleep", lambda *_: None)
    monkeypatch.setattr(lu, "start_agent", lambda base: None)
    monkeypatch.setattr(lu, "kill", lambda pid: None)


def test_stage2_installs_with_backup_and_cleans_up(tmp_path, listening_port):
    base, n, sha = _stage(tmp_path, {"agent.py": "NEW = True\n", "fleet_relay.py": "X = 1\n", "evil.exe": "nope"})
    assert lu.stage2(base, n, sha, 0, listening_port) == 0
    assert (base / "agent.py").read_text() == "NEW = True\n" and (base / "fleet_relay.py").exists()
    assert not (base / "evil.exe").exists()                       # only allow-listed files
    backup = next((base / "backup_updates").glob("legacy_*"))
    assert (backup / "agent.py").read_text() == "OLD = True\n"
    assert not list((base / "downloads").glob(f"{lu.PART_PREFIX}*"))  # chunks removed


@pytest.mark.parametrize("bad", ["def broken(:\n", "import module_that_does_not_exist_xyz\n"])
def test_stage2_leaves_old_agent_untouched_when_new_code_is_broken(tmp_path, listening_port, bad):
    base, n, sha = _stage(tmp_path, {"agent.py": bad})
    assert lu.stage2(base, n, sha, 0, listening_port) == 1
    assert (base / "agent.py").read_text() == "OLD = True\n"


def test_stage2_rejects_tampered_chunks(tmp_path, listening_port):
    base, n, sha = _stage(tmp_path, {"agent.py": "NEW = True\n"})
    (base / "downloads" / f"{lu.PART_PREFIX}000").write_bytes(b"tampered")
    assert lu.stage2(base, n, sha, 0, listening_port) == 1
    assert (base / "agent.py").read_text() == "OLD = True\n"


def test_stage2_rolls_back_if_new_agent_never_comes_up(tmp_path, monkeypatch):
    base, n, sha = _stage(tmp_path, {"agent.py": "NEW = True\n"})
    monkeypatch.setattr(lu, "port_open", lambda port, timeout=1.0: False)
    results = iter([False, True])            # new agent fails; old one comes back after rollback
    monkeypatch.setattr(lu, "wait_for_agent", lambda port, secs: next(results))
    assert lu.stage2(base, n, sha, 0, 1) == 2
    assert (base / "agent.py").read_text() == "OLD = True\n"


def test_agent_port_read_from_agent_env(tmp_path):
    (tmp_path / "agent.env").write_text("PC_NAME=x\nAGENT_PORT=9077\n")
    assert lu.agent_port(tmp_path) == 9077
    assert lu.agent_port(tmp_path / "missing") == 9010


def test_unknown_command_reply_becomes_actionable():
    res = mark_outdated({"ok": False, "error": "Unknown command: 'tracking'"}, "Damien 2nd PC", "tracking")
    assert res["outdated_agent"] and "/update" in res["error"] and "Damien 2nd PC" in res["error"]
    assert mark_outdated({"ok": False, "error": "timeout"}, "PC", "x") == {"ok": False, "error": "timeout"}


def test_bot_falls_back_to_compatibility_update(monkeypatch):
    import bot
    calls = []

    async def send(pc, cmd, params=None, timeout=30.0, retries=1, use_legacy=False):
        calls.append((cmd, params or {}))
        if cmd == "agent_update":
            return mark_outdated({"ok": False, "error": "Unknown command: 'agent_update'"}, pc, cmd)
        if cmd == "file_upload":
            return {"ok": True, "path": "C:\\PCSentinel\\downloads\\" + params["filename"]}
        if cmd == "cmd":
            return {"ok": True, "output": "SENTINEL_UPDATER_STARTED python=C:\\Py\\python.exe"}
        return {"ok": False}

    relay = AsyncMock()
    relay.is_connected = True
    relay.send_command = send
    relay.get_pc_list = lambda: {"Old": {"status": "online"}}
    monkeypatch.setattr(bot, "commander_relay", relay)
    client = bot.AgentClient({"name": "Old", "ip": "10.0.0.8"}, "s" * 40)
    res = asyncio.run(client.push_agent_update(zip_b64="eA=="))
    assert res["ok"] and res["legacy"]
    cmds = [c for c, _ in calls]
    assert cmds[0] == "agent_update" and cmds[-1] == "cmd" and cmds.count("file_upload") >= 2
    command = calls[-1][1]["command"]
    assert 'cd /d "C:\\PCSentinel"' in command and "python_path.txt" in command and "--sha256" in command
    assert ".env" not in command  # old agents' /cmd filter blocks any command containing ".env"


def test_updater_only_deletes_its_uploaded_copy(tmp_path, listening_port):
    """Regression: the self-cleanup once deleted the repo's own legacy_updater.py during tests."""
    from pathlib import Path
    repo_copy = Path(lu.__file__).resolve()
    base, n, sha = _stage(tmp_path, {"agent.py": "NEW = True\n"})
    assert lu.stage2(base, n, sha, 0, listening_port) == 0
    assert repo_copy.exists()
