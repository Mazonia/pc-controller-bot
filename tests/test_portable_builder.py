"""Portable SSD/USB installer builder (build_portable.py)."""
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import build_portable as bp

REAL_ROOT = Path(bp.__file__).resolve().parent
SECRET = "enrollment-secret-for-tests-0123456789abcdef"
PC_KEY = "private-per-pc-key-that-must-never-leave-the-bot-0123"
PIN = "918273"
TOKEN = "123456:TEST-token"


@pytest.fixture
def owner_root(tmp_path):
    """A fake bot folder: agent files + the owner's secrets."""
    root = tmp_path / "bot"
    root.mkdir()
    for name in bp.AGENT_FILES:
        shutil.copy2(REAL_ROOT / name, root / name)
    (root / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nAUTHORIZED_USER_IDS=42\nBOT_PIN={PIN}\n"
                               f"FLEET_SECRET=stale-secret-from-env-0123456789\n")
    (root / "fleet.json").write_text(json.dumps({
        "secret": SECRET, "fleet_id": "a1b2c3d4e5f6",
        "pcs": [{"name": "PC1", "pc_key": PC_KEY}]}))
    return root


def _all_text(folder: Path) -> str:
    out = []
    for f in folder.rglob("*"):
        if f.is_file() and f.suffix != ".zip":
            out.append(f.read_bytes().decode("utf-8", errors="ignore"))
    return "\n".join(out)


def test_clean_layout_and_minimal_config(owner_root, tmp_path):
    out = bp.build(tmp_path / "drive", with_runtime=False, root=owner_root)
    assert sorted(p.name for p in out.iterdir()) == ["CHECK-PC.bat", "INSTALL.bat", "README.txt", "UNINSTALL.bat", "files"]
    cfg = bp.read_env(out / "files" / "deploy_config.env")
    assert cfg["FLEET_SECRET"] == SECRET            # fleet.json wins over a stale .env value
    assert cfg["FLEET_ID"] == "a1b2c3d4e5f6" and cfg["TELEGRAM_BOT_TOKEN"] == TOKEN
    assert cfg["ENABLE_AGENT_TELEGRAM_STARTUP"] == "false"
    assert set(cfg) <= set(bp.DEPLOY_KEYS) | {"ENABLE_AGENT_TELEGRAM_STARTUP"}
    text = _all_text(out)
    assert PC_KEY not in text and PIN not in text and "BOT_PIN" not in text
    assert not (out / "files" / "fleet.json").exists()
    manifest = json.loads((out / "files" / "MANIFEST.json").read_text())
    assert manifest["agent.py"] == bp.sha256_file(out / "files" / "agent.py")


def test_launchers_call_the_engine(owner_root, tmp_path):
    out = bp.build(tmp_path / "drive", with_runtime=False, root=owner_root)
    assert 'call "%~dp0files\\install.bat"' in (out / "INSTALL.bat").read_text()
    assert 'call "%~dp0files\\uninstall.bat"' in (out / "UNINSTALL.bat").read_text()


def test_runtime_copied_once_and_reused(owner_root, tmp_path):
    fake_rt = tmp_path / "rt.zip"
    with zipfile.ZipFile(fake_rt, "w") as zf:
        zf.writestr("pc-sentinel-agent.exe", "x")
    out = bp.build(tmp_path / "drive", with_runtime=True, root=owner_root, runtime_zip=fake_rt)
    rt = out / "files" / "runtime.zip"
    assert rt.exists() and (out / "files" / "runtime.id").read_text() == bp.runtime_id()
    first = rt.stat().st_mtime_ns
    bp.build(tmp_path / "drive", with_runtime=True, root=owner_root, runtime_zip=fake_rt)
    assert rt.stat().st_mtime_ns == first           # unchanged runtime is not re-copied


def test_clean_old_layout_only_removes_known_files(owner_root, tmp_path):
    drive = tmp_path / "drive"
    drive.mkdir()
    for name in ("1-CLICK-INSTALL.bat", "agent.py", "fleet.json", "deploy_config.env"):
        (drive / name).write_text("old")
    (drive / "wheels").mkdir()
    (drive / "wheels" / "x-1.0-py3-none-any.whl").write_text("w")
    (drive / "holiday-photo.jpg").write_text("keep me")
    bp.build(drive, with_runtime=False, root=owner_root, clean_old=True)
    assert not (drive / "fleet.json").exists() and not (drive / "1-CLICK-INSTALL.bat").exists()
    assert not (drive / "wheels").exists()
    assert (drive / "holiday-photo.jpg").read_text() == "keep me"


def test_refuses_weak_secret_and_missing_token():
    assert bp.validate_config({"FLEET_SECRET": "short", "TELEGRAM_BOT_TOKEN": TOKEN, "AUTHORIZED_USER_IDS": "42"})
    assert bp.validate_config({"FLEET_SECRET": SECRET, "TELEGRAM_BOT_TOKEN": "", "AUTHORIZED_USER_IDS": "42"})
    assert bp.validate_config({"FLEET_SECRET": SECRET, "TELEGRAM_BOT_TOKEN": TOKEN, "AUTHORIZED_USER_IDS": "42"}) == []


def test_install_registration_stores_no_secret(tmp_path):
    target = tmp_path / "installed_pcs.json"
    subprocess.run([sys.executable, str(REAL_ROOT / "register_target_pc.py"), str(target), "NEWPC"], check=True,
                   capture_output=True)
    data = json.loads(target.read_text())
    assert "secret" not in data and data["pcs"][0]["name"] == "NEWPC"


def test_install_bat_uses_runtime_and_never_touches_fleet_json():
    src = (REAL_ROOT / "install.bat").read_text(encoding="utf-8")
    assert "runtime.zip" in src and "goto :deps_done" in src and "System32\\tar.exe" in src
    assert "fleet.json" not in src
    assert "INSTALLED & " not in src   # '&' inside echo splits the command in batch
