#!/usr/bin/env python3
"""
PC Remote Sentinel — Compatibility Updater for old agents

Agents installed before the OTA feature (Nov 2026) don't understand the
"agent_update" command. They do support "file_upload" and "cmd", so the bot:
  1. uploads the update bundle in chunks + this script into <agent>/downloads/
  2. runs this script through "cmd".

Stage 1 (runs inside the old agent's shell, must return fast):
  verify the chunks' SHA-256, then relaunch itself detached as stage 2.
Stage 2 (detached, survives the agent restart):
  extract → compile-check → test-import the new agent → back up → install →
  stop the old agent (its run loop restarts it on the new code) → confirm the
  new agent is listening, otherwise roll back.

Standard library only (psutil used if available). Compatible with Python 3.8+.
"""

import argparse
import hashlib
import io
import os
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ALLOWED_FILES = {
    "agent.py", "fleet_relay.py", "system_controller.py", "screen_caster.py",
    "diagnose_agent.py", "requirements_agent.txt", "start_agent.bat", "start_agent_hidden.vbs",
}
PART_PREFIX = "sentinel_update.part"
STARTED_MARKER = "SENTINEL_UPDATER_STARTED"


def log(base: Path, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(base / "legacy_update.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def read_bundle(downloads: Path, parts: int) -> bytes:
    data = b""
    for i in range(parts):
        p = downloads / f"{PART_PREFIX}{i:03d}"
        if not p.exists():
            raise FileNotFoundError(f"missing chunk {p.name}")
        data += p.read_bytes()
    return data


def cleanup_parts(downloads: Path, parts: int) -> None:
    for i in range(parts):
        try:
            (downloads / f"{PART_PREFIX}{i:03d}").unlink()
        except Exception:
            pass


def remove_self_if_uploaded(base: Path) -> None:
    """Delete this script only when it is the copy the bot uploaded into <agent>/downloads/."""
    me = Path(os.path.abspath(__file__))
    try:
        if me.parent.resolve() == (base / "downloads").resolve():
            me.unlink()
    except Exception:
        pass


def find_agent_pid() -> int:
    """Walk up from this process to the agent that ran us through its shell."""
    try:
        import psutil
        proc = psutil.Process(os.getpid()).parent()
        for _ in range(6):
            if proc is None:
                break
            cmd = " ".join(proc.cmdline()).lower()
            if "agent.py" in cmd:
                return proc.pid
            proc = proc.parent()
    except Exception:
        pass
    return 0


def port_open(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def kill(pid: int) -> None:
    if not pid:
        return
    try:
        import psutil
        psutil.Process(pid).kill()
        return
    except Exception:
        pass
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def start_agent(base: Path) -> None:
    """Start the agent if nothing restarted it (no run loop)."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    vbs = base / "start_agent_hidden.vbs"
    try:
        if sys.platform == "win32" and vbs.exists():
            subprocess.Popen(["wscript.exe", str(vbs)], cwd=str(base), creationflags=flags)
        else:
            subprocess.Popen([sys.executable, str(base / "agent.py")], cwd=str(base),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags, start_new_session=(sys.platform != "win32"))
    except Exception as e:
        log(base, f"start_agent failed: {e}")


def wait_for_agent(port: int, seconds: int) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if port_open(port):
            return True
        time.sleep(2)
    return False


def agent_port(base: Path) -> int:
    """AGENT_PORT from agent.env (installs may use a custom port), default 9010."""
    try:
        for line in (base / "agent.env").read_text(encoding="utf-8", errors="ignore").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "AGENT_PORT" and v.strip().isdigit():
                return int(v.strip())
    except Exception:
        pass
    return 9010


def stage2(base: Path, parts: int, sha: str, agent_pid: int, port: int) -> int:
    downloads = base / "downloads"
    staging = base / "_legacy_update_staging"
    backup = base / "backup_updates" / f"legacy_{int(time.time())}"
    time.sleep(3)  # let the old agent deliver its reply first
    log(base, f"stage 2 started (agent pid {agent_pid})")
    try:
        blob = read_bundle(downloads, parts)
        if hashlib.sha256(blob).hexdigest() != sha:
            log(base, "checksum mismatch, aborting")
            return 1
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        installed = []
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for member in zf.namelist():
                name = Path(member).name
                if name in ALLOWED_FILES:
                    (staging / name).write_bytes(zf.read(member))
                    installed.append(name)
        if "agent.py" not in installed:
            log(base, "bundle has no agent.py, aborting")
            return 1

        import py_compile
        for name in installed:
            if name.endswith(".py"):
                py_compile.compile(str(staging / name), doraise=True)

        # The new agent must import cleanly with THIS interpreter before we touch anything.
        probe = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import agent", str(staging)],
            cwd=str(staging), capture_output=True, text=True, timeout=120,
        )
        if probe.returncode != 0:
            log(base, "new agent failed to import, aborting:\n" + (probe.stderr or probe.stdout)[-1500:])
            return 1

        backup.mkdir(parents=True, exist_ok=True)
        for name in installed:
            if (base / name).exists():
                shutil.copy2(base / name, backup / name)
        for name in installed:
            shutil.copy2(staging / name, base / name)
        log(base, f"installed {installed}; backup in {backup}")
    except Exception as e:
        log(base, f"update failed before install, old agent untouched: {e!r}")
        return 1
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        cleanup_parts(downloads, parts)

    # Swap: stop the old agent; its start_agent.bat loop relaunches agent.py (now new).
    kill(agent_pid)
    time.sleep(8)
    if not port_open(port):
        start_agent(base)
    if wait_for_agent(port, 90):
        log(base, "new agent is up — update complete")
        remove_self_if_uploaded(base)
        return 0

    log(base, "new agent did not come up within 90s — rolling back")
    for f in backup.iterdir():
        shutil.copy2(f, base / f.name)
    try:
        import psutil
        for p in psutil.process_iter(["pid", "cmdline"]):
            cmd = " ".join(p.info.get("cmdline") or []).lower()
            if "agent.py" in cmd and str(base).lower() in cmd and p.pid != os.getpid():
                p.kill()
    except Exception:
        pass
    time.sleep(8)
    if not port_open(port):
        start_agent(base)
    log(base, "rollback done" if wait_for_agent(port, 60) else "rollback done but agent not answering")
    return 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--parts", type=int, required=True)
    ap.add_argument("--sha256", required=True)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--stage2", action="store_true")
    ap.add_argument("--agent-pid", type=int, default=0)
    a = ap.parse_args()
    base = Path(a.base)
    a.port = a.port or agent_port(base)

    if a.stage2:
        return stage2(base, a.parts, a.sha256.lower(), a.agent_pid, a.port)

    # Stage 1: verify quickly, then detach so the agent's shell returns immediately.
    try:
        blob = read_bundle(base / "downloads", a.parts)
    except Exception as e:
        print(f"SENTINEL_UPDATER_ERROR missing chunks: {e}")
        return 1
    if hashlib.sha256(blob).hexdigest() != a.sha256.lower():
        print("SENTINEL_UPDATER_ERROR checksum mismatch")
        return 1
    args = [sys.executable, os.path.abspath(__file__), "--stage2", "--base", str(base), "--parts", str(a.parts),
            "--sha256", a.sha256, "--port", str(a.port), "--agent-pid", str(find_agent_pid())]
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  cwd=str(base), close_fds=True)
    if sys.platform == "win32":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)
    log(base, "stage 1 ok, stage 2 launched")
    print(f"{STARTED_MARKER} python={sys.executable}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
