#!/usr/bin/env python3
"""
PC Remote Sentinel — Portable SSD / USB Installer Builder

Run on YOUR (bot owner's) PC. Creates a clean, fully offline installer:

    <drive or folder>\\PC-Sentinel\\
        INSTALL.bat      ← double-click on the target PC (that's all)
        UNINSTALL.bat
        CHECK-PC.bat
        README.txt
        files\\           ← everything else (agent, runtime, config)

What makes it quick and clean on the target PC:
  • files\\runtime.zip is a private, prebuilt Python 3.14 (official "embeddable"
    build) with every agent package already installed. The installer just unpacks
    it to C:\\PCSentinel\\Python — no Python install, no pip, no internet, nothing
    touches the PC's own Python, no registry entries. Re-installs skip the unpack
    when the runtime is unchanged.
  • Only what agents need goes on the drive. Never your bot .env, BOT_PIN,
    fleet.json or any PC's private key: deploy_config.env is generated with just
    the enrollment settings.

Usage:
    python build_portable.py                  # pick a removable drive interactively
    python build_portable.py --drive E        # build on E:\\PC-Sentinel
    python build_portable.py --dest D:\\Temp   # build into any folder
    python build_portable.py --clean-old      # also remove the old loose-file layout from the drive root
    python build_portable.py --no-runtime     # skip the runtime (falls back to Python installer + wheels)
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "portable_cache"
PY_EMBED_VERSION = "3.14.10"
PY_EMBED_URL = f"https://www.python.org/ftp/python/{PY_EMBED_VERSION}/python-{PY_EMBED_VERSION}-embed-amd64.zip"
FOLDER_NAME = "PC-Sentinel"
RUNTIME_LAYOUT = 2  # bump when the runtime's construction changes (invalidates cached runtimes)

AGENT_FILES = [
    "agent.py", "fleet_relay.py", "system_controller.py", "screen_caster.py",
    "requirements_agent.txt", "start_agent.bat", "start_agent_hidden.vbs",
    "install.bat", "uninstall.bat", "DIAGNOSE-PC.bat", "diagnose_agent.py", "register_target_pc.py",
]
OPTIONAL_FILES = ["cloudflared.exe"]
FALLBACK_FILES = ["python-installer.exe"]          # only with --with-fallback / --no-runtime

# Keys copied into the drive's deploy_config.env. Nothing else (no BOT_PIN, no per-PC keys).
DEPLOY_KEYS = ["FLEET_SECRET", "FLEET_ID", "TELEGRAM_BOT_TOKEN", "AUTHORIZED_USER_IDS",
               "MQTT_BROKER", "MQTT_PORT", "MQTT_USE_TLS", "AGENT_PORT", "STREAM_PORT"]
DEPLOY_DEFAULTS = {"MQTT_BROKER": "broker.emqx.io", "MQTT_PORT": "8883", "MQTT_USE_TLS": "true",
                   "AGENT_PORT": "9010", "STREAM_PORT": "8585"}

# Files the old prepare_usb.bat / UPDATE-SSD.bat scattered over the drive root.
OLD_LAYOUT_FILES = [
    "1-CLICK-INSTALL.bat", "install.bat", "uninstall.bat", "agent.py", "fleet_relay.py",
    "system_controller.py", "screen_caster.py", "requirements_agent.txt", "start_agent.bat",
    "start_agent_hidden.vbs", "sync_fleet.bat", "sync_fleet.py", "register_target_pc.py",
    "DIAGNOSE-PC.bat", "diagnose_agent.py", "UPDATE-SSD.bat", "prepare_usb.bat", "INSTRUCTIONS.txt",
    "deploy_config.env", "fleet.json", "cloudflared.exe", "python-installer.exe",
]

IMPORT_CHECK = ("import fastapi, uvicorn, multipart, paho.mqtt.client, cryptography, httpx, psutil, PIL, "
                "numpy, cv2, av, dotenv, loguru, win32api, certifi; print('RUNTIME_OK')")

README = """PC REMOTE SENTINEL — PORTABLE INSTALLER
========================================

INSTALL ON A PC (works fully offline)
  1. Plug in this drive and open the PC-Sentinel folder.
  2. Double-click INSTALL.bat and click "Yes" on the Windows prompt.
  3. Wait for the green "INSTALLED" screen (usually under a minute).
  4. Unplug the drive. The agent runs silently and starts with Windows.

  If the PC has internet, it appears in your Telegram bot (/pcs) right away.
  If not, it connects by itself as soon as it gets online.

OTHER TOOLS
  CHECK-PC.bat    shows whether the agent is running and connected
  UNINSTALL.bat   removes everything from the PC (files, tasks, firewall rules)

NOTES
  • Everything installs into C:\\PCSentinel. The PC's own Python (if any) is not touched.
  • This drive holds your fleet's enrollment secret and bot token — keep it safe.
    If it is lost, run /rotatesecret in the bot and rebuild the drive.
  • Built: {built}  ·  agent protocol v{proto}
"""


def say(msg: str) -> None:
    print(msg, flush=True)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_env(path: Path) -> dict:
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def deploy_config(root: Path) -> dict:
    """Enrollment settings for new agents. fleet.json is authoritative for the secret (rotation writes there)."""
    env = {**read_env(root / "deploy_config.env"), **read_env(root / ".env")}
    cfg = {k: env[k] for k in DEPLOY_KEYS if env.get(k)}
    fleet_path = root / "fleet.json"
    if fleet_path.exists():
        try:
            fleet = json.loads(fleet_path.read_text(encoding="utf-8"))
            if fleet.get("secret"):
                cfg["FLEET_SECRET"] = fleet["secret"]
            if fleet.get("fleet_id"):
                cfg["FLEET_ID"] = fleet["fleet_id"]
        except Exception:
            pass
    for k, v in DEPLOY_DEFAULTS.items():
        cfg.setdefault(k, v)
    cfg["ENABLE_AGENT_TELEGRAM_STARTUP"] = "false"
    return cfg


def validate_config(cfg: dict) -> list:
    sys.path.insert(0, str(ROOT))
    from fleet_relay import is_weak_secret
    problems = []
    if is_weak_secret(cfg.get("FLEET_SECRET")):
        problems.append("FLEET_SECRET is missing or weak — run /rotatesecret in the bot first.")
    tok = cfg.get("TELEGRAM_BOT_TOKEN", "")
    if not tok or "your_" in tok or ":" not in tok:
        problems.append("TELEGRAM_BOT_TOKEN missing from .env / deploy_config.env.")
    ids = cfg.get("AUTHORIZED_USER_IDS", "")
    if not ids or not any(p.strip().isdigit() and p.strip() != "0" for p in ids.split(",")):
        problems.append("AUTHORIZED_USER_IDS missing from .env / deploy_config.env.")
    return problems


# ── runtime ─────────────────────────────────────────────────────────────

def runtime_id() -> str:
    """Changes whenever the Python version, requirements or bundled wheels change."""
    h = hashlib.sha256(f"{PY_EMBED_VERSION}|layout{RUNTIME_LAYOUT}".encode())
    h.update((ROOT / "requirements_agent.txt").read_bytes())
    wheels = ROOT / "wheels"
    if wheels.exists():
        for w in sorted(wheels.glob("*.whl")):
            h.update(w.name.encode())
    return h.hexdigest()[:16]


def get_embed_zip() -> Path:
    CACHE.mkdir(exist_ok=True)
    target = CACHE / f"python-{PY_EMBED_VERSION}-embed-amd64.zip"
    if not target.exists():
        say(f"[*] Downloading Python {PY_EMBED_VERSION} embeddable runtime (one-time, ~11 MB)...")
        tmp = target.with_suffix(".part")
        urllib.request.urlretrieve(PY_EMBED_URL, tmp)
        with zipfile.ZipFile(tmp) as zf:
            if "python.exe" not in zf.namelist():
                raise RuntimeError("downloaded file is not the Python embeddable package")
        tmp.replace(target)
    return target


def pip_install_target(site: Path, offline: bool) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
           "--target", str(site), "--platform", "win_amd64", "--python-version", PY_EMBED_VERSION.rsplit(".", 1)[0],
           "--implementation", "cp", "--only-binary=:all:", "--no-compile", "--upgrade",
           "-r", str(ROOT / "requirements_agent.txt")]
    if (ROOT / "wheels").exists():
        cmd += ["--find-links", str(ROOT / "wheels")]
    if offline:
        cmd.append("--no-index")
    return subprocess.run(cmd, capture_output=True, text=True)


def build_runtime(rid: str) -> Path:
    """Embeddable Python + all agent packages, zipped. Cached by runtime_id."""
    cached = CACHE / f"runtime-{rid}.zip"
    if cached.exists():
        say(f"[OK] Using cached runtime {cached.name}")
        return cached
    embed = get_embed_zip()
    with tempfile.TemporaryDirectory(prefix="sentinel_rt_") as tmp:
        rt = Path(tmp) / "Python"
        with zipfile.ZipFile(embed) as zf:
            zf.extractall(rt)
        # Enable site-packages (and .pth processing, needed by pywin32) in the embeddable build.
        pth = next(rt.glob("python3*._pth"))
        lines = [l for l in pth.read_text().splitlines() if l.strip() not in ("#import site", "import site")]
        # ".." = C:\PCSentinel (the agent folder), since embeddable Python ignores the script's own dir.
        lines += ["Lib\\site-packages", "..", "import site"]
        pth.write_text("\n".join(lines) + "\n")
        site = rt / "Lib" / "site-packages"
        site.mkdir(parents=True)

        say("[*] Installing agent packages into the runtime (offline from wheels/)...")
        res = pip_install_target(site, offline=True)
        if res.returncode != 0:
            say("[!] Offline wheels incomplete; fetching missing packages online...")
            res = pip_install_target(site, offline=False)
            if res.returncode != 0:
                raise RuntimeError("pip failed:\n" + (res.stderr or res.stdout)[-2000:])
        shutil.copy2(rt / "python.exe", rt / "pc-sentinel-agent.exe")  # clear name in Task Manager
        (rt / ".runtime_id").write_text(rid)

        if sys.platform == "win32":
            say("[*] Verifying the runtime imports every agent dependency...")
            chk = subprocess.run([str(rt / "pc-sentinel-agent.exe"), "-c", IMPORT_CHECK],
                                 capture_output=True, text=True, timeout=180)
            if "RUNTIME_OK" not in chk.stdout:
                raise RuntimeError("runtime import check failed:\n" + (chk.stderr or chk.stdout)[-2000:])
            # Same layout as the target PC (C:\PCSentinel\agent.py + C:\PCSentinel\Python\), and run
            # agent.py as a script exactly like start_agent.bat does — no sys.path help from us.
            for name in ("agent.py", "fleet_relay.py", "system_controller.py", "screen_caster.py"):
                shutil.copy2(ROOT / name, Path(tmp) / name)
            agent_chk = subprocess.run(
                [str(rt / "pc-sentinel-agent.exe"), "-c",
                 "import runpy, sys; sys.argv=['agent.py']; "
                 "runpy.run_path(r'" + str(Path(tmp) / "agent.py") + "', run_name='agent_check'); print('AGENT_OK')"],
                capture_output=True, text=True, timeout=180, cwd=tmp)
            if "AGENT_OK" not in agent_chk.stdout:
                raise RuntimeError("agent failed to import on the runtime:\n" + (agent_chk.stderr or agent_chk.stdout)[-2000:])

        say("[*] Compressing runtime...")
        part = cached.with_suffix(".part")
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for f in sorted(rt.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts:
                    zf.write(f, f.relative_to(rt).as_posix())
        part.replace(cached)
    for old in CACHE.glob("runtime-*.zip"):
        if old != cached:
            old.unlink()
    return cached


# ── drive selection ─────────────────────────────────────────────────────

def removable_drives() -> list:
    if sys.platform != "win32":
        return []
    import ctypes
    import string
    out = []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i) and letter != "C":
            root = f"{letter}:\\"
            dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
            if dtype in (2, 3):  # removable, fixed (external SSDs often report fixed)
                try:
                    free = shutil.disk_usage(root).free / 1024 ** 3
                except OSError:
                    continue
                out.append((letter, "removable" if dtype == 2 else "drive", free))
    return out


def choose_destination(args) -> Path:
    if args.dest:
        return Path(args.dest)
    if args.drive:
        letter = args.drive.strip(":\\/")[0].upper()
        return Path(letter + ":\\")
    drives = removable_drives()
    if not drives:
        raise SystemExit("[X] No external drive found. Plug one in, or use --dest <folder>.")
    say("Connected drives:")
    for letter, kind, free in drives:
        marker = "  (has PC-Sentinel)" if (Path(f"{letter}:\\") / FOLDER_NAME).exists() else ""
        say(f"   {letter}:  {kind}, {free:.1f} GB free{marker}")
    pick = input("Drive letter to build on: ").strip().rstrip(":\\").upper()[:1]
    if pick not in {d[0] for d in drives}:
        raise SystemExit("[X] Not one of the listed drives.")
    return Path(f"{pick}:\\")


# ── build ───────────────────────────────────────────────────────────────

def write_launchers(out: Path) -> None:
    def bat(name, target, title):
        (out / name).write_text(
            "@echo off\r\n"
            f"title {title}\r\n"
            f'if not exist "%~dp0files\\{target}" (echo [X] files\\{target} is missing. Rebuild this drive. & pause & exit /b 1)\r\n'
            f'call "%~dp0files\\{target}" %*\r\n', encoding="ascii")
    bat("INSTALL.bat", "install.bat", "PC Remote Sentinel - Install")
    bat("UNINSTALL.bat", "uninstall.bat", "PC Remote Sentinel - Uninstall")
    bat("CHECK-PC.bat", "DIAGNOSE-PC.bat", "PC Remote Sentinel - Check this PC")


def clean_old_layout(drive_root: Path) -> list:
    removed = []
    for name in OLD_LAYOUT_FILES:
        p = drive_root / name
        if p.is_file():
            p.unlink()
            removed.append(name)
    wheels = drive_root / "wheels"
    if wheels.is_dir() and all(f.suffix == ".whl" for f in wheels.iterdir()):
        shutil.rmtree(wheels)
        removed.append("wheels\\")
    return removed


def build(dest_root: Path, with_runtime: bool = True, with_fallback: bool = False,
          clean_old: bool = False, root: Path = ROOT, runtime_zip: Path = None) -> Path:
    cfg = deploy_config(root)
    out = dest_root / FOLDER_NAME
    files = out / "files"
    files.mkdir(parents=True, exist_ok=True)

    say(f"[*] Building portable installer at {out}")
    for name in AGENT_FILES:
        shutil.copy2(root / name, files / name)
    for name in OPTIONAL_FILES + (FALLBACK_FILES if with_fallback or not with_runtime else []):
        if (root / name).exists():
            if not (files / name).exists() or sha256_file(root / name) != sha256_file(files / name):
                shutil.copy2(root / name, files / name)

    if with_fallback or not with_runtime:
        if (root / "wheels").exists():
            (files / "wheels").mkdir(exist_ok=True)
            for w in (root / "wheels").glob("*.whl"):
                if not (files / "wheels" / w.name).exists():
                    shutil.copy2(w, files / "wheels" / w.name)
    elif (files / "wheels").exists():
        shutil.rmtree(files / "wheels")
        (files / "python-installer.exe").unlink(missing_ok=True)

    lines = ["# PC Remote Sentinel — agent enrollment settings (generated by build_portable.py)",
             "# Contains the fleet ENROLLMENT secret and bot token. Keep this drive safe."]
    lines += [f"{k}={v}" for k, v in cfg.items()]
    (files / "deploy_config.env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    if with_runtime:
        rid = runtime_id()
        src = runtime_zip or build_runtime(rid)
        on_drive = (files / "runtime.id").read_text(errors="ignore").strip() if (files / "runtime.id").exists() else ""
        if not (files / "runtime.zip").exists() or on_drive != rid:
            say("[*] Copying runtime to the drive...")
            shutil.copy2(src, files / "runtime.zip")
        (files / "runtime.id").write_text(rid)
    else:
        (files / "runtime.zip").unlink(missing_ok=True)
        (files / "runtime.id").unlink(missing_ok=True)

    write_launchers(out)
    sys.path.insert(0, str(root))
    try:
        from fleet_relay import AGENT_PROTOCOL_VERSION as proto
    except Exception:
        proto = "?"
    from datetime import datetime
    (out / "README.txt").write_text(README.format(built=datetime.now().strftime("%Y-%m-%d %H:%M"), proto=proto),
                                    encoding="utf-8")
    for stale in ("fleet.json", ".env"):
        (files / stale).unlink(missing_ok=True)

    # Manifest + read-back verification (catches failing flash drives at build time).
    manifest = {}
    for f in sorted(files.rglob("*")):
        if f.is_file() and f.name not in ("MANIFEST.json", "installed_pcs.json"):
            manifest[f.relative_to(files).as_posix()] = sha256_file(f)
    (files / "MANIFEST.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    bad = [n for n, h in manifest.items() if sha256_file(files / n) != h]
    if bad:
        raise RuntimeError(f"Drive read-back failed for: {bad}")

    if clean_old:
        removed = clean_old_layout(dest_root)
        if removed:
            say(f"[OK] Removed old loose files from {dest_root}: {', '.join(removed)}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--drive")
    ap.add_argument("--dest")
    ap.add_argument("--no-runtime", action="store_true")
    ap.add_argument("--with-fallback", action="store_true", help="also ship python-installer.exe + wheels")
    ap.add_argument("--clean-old", action="store_true", help="remove the old loose-file layout from the drive root")
    ap.add_argument("--yes", action="store_true", help="don't ask questions")
    args = ap.parse_args()

    cfg = deploy_config(ROOT)
    problems = validate_config(cfg)
    if problems:
        for p in problems:
            say(f"[X] {p}")
        return 1

    dest = choose_destination(args)
    if not args.clean_old and not args.yes and any((dest / n).is_file() for n in ("1-CLICK-INSTALL.bat", "fleet.json")):
        say(f"\n[!] {dest} has the OLD installer layout (loose files at the root, including fleet.json,")
        say("    which can contain every PC's private key).")
        args.clean_old = input("    Remove those old files now? [Y/n]: ").strip().lower() in ("", "y", "yes")

    out = build(dest, with_runtime=not args.no_runtime, with_fallback=args.with_fallback, clean_old=args.clean_old)
    size = sum(f.stat().st_size for f in out.rglob("*") if f.is_file()) / 1024 ** 2
    say("")
    say("=" * 62)
    say(f"  [OK] PORTABLE INSTALLER READY: {out}  ({size:.0f} MB)")
    say("=" * 62)
    say("  On each target PC: open PC-Sentinel and double-click INSTALL.bat.")
    if cfg.get("FLEET_ID"):
        say("  New PCs join with the enrollment secret; the bot will offer to issue their own key.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
