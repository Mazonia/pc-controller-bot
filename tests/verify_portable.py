"""
Validate a built portable installer (made by build_portable.py).

    python tests/verify_portable.py E:\\PC-Sentinel
    python tests/verify_portable.py            # searches drives D:-Z: for \\PC-Sentinel

Checks: layout, manifest hashes (catches a failing drive), no owner secrets on the
drive, config completeness, Python sources compile, and that the bundled runtime
actually starts and imports the agent's dependencies.
"""
import json
import hashlib
import py_compile
import string
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


def find_folder() -> Path:
    for letter in string.ascii_uppercase[3:]:
        p = Path(f"{letter}:\\PC-Sentinel")
        if (p / "INSTALL.bat").exists():
            return p
    raise SystemExit("No PC-Sentinel folder found on drives D:-Z:. Pass the folder path.")


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else find_folder()
    files = folder / "files"
    print(f"=== Validating portable installer at {folder} ===\n")

    for name in ("INSTALL.bat", "UNINSTALL.bat", "CHECK-PC.bat", "README.txt"):
        assert (folder / name).exists(), f"missing {name}"
    for name in ("install.bat", "uninstall.bat", "agent.py", "fleet_relay.py", "system_controller.py",
                 "screen_caster.py", "start_agent.bat", "start_agent_hidden.vbs", "deploy_config.env", "MANIFEST.json"):
        assert (files / name).exists(), f"missing files\\{name}"
    print("[OK] Layout complete")

    manifest = json.loads((files / "MANIFEST.json").read_text())
    bad = [n for n, h in manifest.items() if not (files / n).exists() or sha(files / n) != h]
    assert not bad, f"corrupted/missing files (drive failing?): {bad}"
    print(f"[OK] {len(manifest)} files match MANIFEST.json")

    assert not (files / "fleet.json").exists() and not (folder / "fleet.json").exists(), "fleet.json must not be on the drive"
    cfg = dict(l.split("=", 1) for l in (files / "deploy_config.env").read_text().splitlines() if "=" in l and not l.startswith("#"))
    assert "BOT_PIN" not in cfg, "BOT_PIN must not be on the drive"
    for k in ("FLEET_SECRET", "TELEGRAM_BOT_TOKEN", "AUTHORIZED_USER_IDS", "MQTT_BROKER"):
        assert cfg.get(k), f"deploy_config.env missing {k}"
    print("[OK] deploy_config.env has enrollment settings only")

    for py in ("agent.py", "fleet_relay.py", "system_controller.py", "screen_caster.py", "diagnose_agent.py"):
        py_compile.compile(str(files / py), doraise=True)
    print("[OK] Python sources compile")

    rt = files / "runtime.zip"
    if rt.exists() and sys.platform == "win32":
        with tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(rt) as zf:
                zf.extractall(Path(tmp) / "Python")
            r = subprocess.run([str(Path(tmp) / "Python" / "pc-sentinel-agent.exe"), "-c",
                                "import fastapi, uvicorn, paho.mqtt.client, cryptography, psutil, PIL, cv2, av, win32api; print('OK')"],
                               capture_output=True, text=True, timeout=180)
            assert "OK" in r.stdout, f"runtime failed: {r.stderr[-800:]}"
        print("[OK] Private runtime starts and imports all agent packages")
    else:
        print("[--] No runtime.zip (fallback build) - skipped runtime check")
    print("\n=== PORTABLE INSTALLER OK ===")


if __name__ == "__main__":
    main()
