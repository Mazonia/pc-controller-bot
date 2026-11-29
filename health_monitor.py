"""
PC Remote Sentinel — Fleet Health Alerts

Pure decision logic (no Telegram, no network) so it can be unit-tested. The bot
feeds it the relay's live PC table every ~30s and sends whatever alerts it returns.

Alerts:
  • offline   — a PC seen online during this bot run has been silent for N minutes
                (plus a "back online" message when it returns)
  • disk      — system drive usage at/above a threshold
  • cpu       — CPU at/above a threshold for a sustained window
  • ram       — RAM at/above a threshold
  • network   — PC joined a network (router) it has never been seen on before
"""

import json
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "offline_minutes": 10,
    "disk_percent": 90,
    "cpu_percent": 90,
    "cpu_minutes": 5,
    "ram_percent": 95,
    "new_network": True,
    "cooldown_hours": 6,
}

# Editable thresholds: name -> (settings key, min, max)
EDITABLE = {
    "offline": ("offline_minutes", 2, 1440),
    "disk": ("disk_percent", 50, 99),
    "cpu": ("cpu_percent", 50, 100),
    "cpuminutes": ("cpu_minutes", 1, 60),
    "ram": ("ram_percent", 50, 100),
    "cooldown": ("cooldown_hours", 1, 72),
}

HYSTERESIS = 5          # a threshold alert re-arms once the value drops this far below it
MAX_KNOWN_NETWORKS = 25


class Alert:
    def __init__(self, pc: str, kind: str, text: str):
        self.pc, self.kind, self.text = pc, kind, text

    def __repr__(self):
        return f"Alert({self.pc!r}, {self.kind!r})"


def network_fingerprint(status: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """
    Identify the network a PC is on. Prefer the router's MAC (survives DHCP and
    distinguishes two homes that both use 192.168.1.x); fall back to link type + /24.
    Returns (kind, value) — kinds are compared separately so an agent upgrade that
    starts reporting the router MAC doesn't trigger a false alarm.
    """
    gw = str(status.get("gateway_mac") or "").upper()
    if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", gw) and gw not in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF"):
        return ("gw", gw)
    ip = str(status.get("ip") or "")
    m = re.match(r"^(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}$", ip)
    if not m or ip.startswith("127."):
        return None
    kind = re.sub(r"\s*\(.*\)\s*$", "", str(status.get("network") or "")).strip() or "LAN"
    return ("net", f"{kind}|{m.group(1)}")


def describe_network(status: Dict[str, Any]) -> str:
    desc = str(status.get("network") or status.get("ip") or "unknown network")
    gw = status.get("gateway_mac")
    return f"{desc}, router {gw}" if gw else desc


class HealthMonitor:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.known_networks: Dict[str, List[List[str]]] = {}
        # runtime-only state
        self._seen_online: set = set()
        self._offline_alerted: set = set()
        self._armed_off: Dict[Tuple[str, str], float] = {}   # (pc, kind) -> time alerted
        self._cpu: Dict[str, Deque[Tuple[float, float]]] = {}
        self.load()

    # ── persistence ──
    def load(self):
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.settings.update({k: v for k, v in data.get("settings", {}).items() if k in DEFAULT_SETTINGS})
                self.known_networks = data.get("known_networks", {})
        except Exception:
            pass

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"settings": self.settings, "known_networks": self.known_networks}, indent=2),
                           encoding="utf-8")
            tmp.replace(self.path)

    def set_value(self, name: str, raw: str) -> str:
        name = name.lower()
        if name not in EDITABLE:
            raise ValueError(f"Unknown setting '{name}'. Use one of: {', '.join(EDITABLE)}")
        key, lo, hi = EDITABLE[name]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError("Value must be a whole number.")
        if not lo <= value <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}.")
        self.settings[key] = value
        self.save()
        return key

    def toggle(self, key: str) -> bool:
        if key not in ("enabled", "new_network"):
            raise ValueError(key)
        self.settings[key] = not self.settings.get(key, True)
        self.save()
        return self.settings[key]

    # ── evaluation ──
    def _fire(self, pc: str, kind: str, now: float) -> bool:
        """True if this (pc, kind) alert may fire now; arms the cooldown."""
        last = self._armed_off.get((pc, kind))
        if last is not None and now - last < self.settings["cooldown_hours"] * 3600:
            return False
        self._armed_off[(pc, kind)] = now
        return True

    def _rearm(self, pc: str, kind: str):
        self._armed_off.pop((pc, kind), None)

    def evaluate(self, pcs: Dict[str, Dict[str, Any]], labels: Optional[Dict[str, str]] = None,
                 now: Optional[float] = None) -> List[Alert]:
        """``pcs`` is the relay's table: name -> last status payload (+ ``last_seen``)."""
        now = now if now is not None else time.time()
        labels = labels or {}
        s = self.settings
        alerts: List[Alert] = []
        learned = False
        if not s.get("enabled", True):
            return alerts

        for name, st in pcs.items():
            label = labels.get(name, name)
            last_seen = float(st.get("last_seen") or 0)
            online = st.get("status") == "online" and now - last_seen <= 90

            # ── offline / back online ──
            if online:
                self._seen_online.add(name)
                if name in self._offline_alerted:
                    self._offline_alerted.discard(name)
                    alerts.append(Alert(name, "recovered", f"🟢 <b>{label}</b> is back online."))
            elif name in self._seen_online and name not in self._offline_alerted and last_seen:
                silent_min = (now - last_seen) / 60
                if silent_min >= s["offline_minutes"]:
                    self._offline_alerted.add(name)
                    alerts.append(Alert(name, "offline",
                                        f"🔴 <b>{label}</b> has been offline for {int(silent_min)} min."))
            if not online:
                continue

            # ── disk / RAM ──
            for kind, field, threshold, emoji, what in (
                ("disk", "disk", s["disk_percent"], "💾", "System drive"),
                ("ram", "ram", s["ram_percent"], "🧠", "Memory"),
            ):
                value = st.get(field)
                if not isinstance(value, (int, float)):
                    continue
                if value >= threshold:
                    if self._fire(name, kind, now):
                        alerts.append(Alert(name, kind, f"{emoji} <b>{label}</b>: {what} at {value:.0f}% (limit {threshold}%)."))
                elif value < threshold - HYSTERESIS:
                    self._rearm(name, kind)

            # ── sustained CPU ──
            cpu = st.get("cpu")
            if isinstance(cpu, (int, float)):
                window = s["cpu_minutes"] * 60
                q = self._cpu.setdefault(name, deque())
                if not q or q[-1][0] != last_seen:
                    q.append((last_seen or now, float(cpu)))
                while q and now - q[0][0] > window + 60:
                    q.popleft()
                span = q[-1][0] - q[0][0] if len(q) > 1 else 0
                if span >= window * 0.8 and all(v >= s["cpu_percent"] for _, v in q):
                    if self._fire(name, "cpu", now):
                        avg = sum(v for _, v in q) / len(q)
                        alerts.append(Alert(name, "cpu", f"🔥 <b>{label}</b>: CPU above {s['cpu_percent']}% for "
                                                         f"{s['cpu_minutes']} min (avg {avg:.0f}%)."))
                elif q and q[-1][1] < s["cpu_percent"] - HYSTERESIS:
                    self._rearm(name, "cpu")

            # ── unfamiliar network ──
            fp = network_fingerprint(st)
            if fp:
                known = self.known_networks.setdefault(name, [])
                same_kind = [k for k in known if k[0] == fp[0]]
                if list(fp) not in known:
                    known.append(list(fp))
                    del known[:-MAX_KNOWN_NETWORKS]
                    learned = True
                    if same_kind and s.get("new_network", True):
                        alerts.append(Alert(name, "network",
                                            f"📍 <b>{label}</b> joined an unfamiliar network: {describe_network(st)}.\n"
                                            f"<i>Expected? Ignore this. Lost or stolen? Use /track or /lockdown.</i>"))
        if learned:
            try:
                self.save()
            except Exception:
                pass
        return alerts

    def summary(self) -> str:
        s = self.settings
        on = lambda b: "✅ on" if b else "⛔ off"
        return (
            f"Alerts: <b>{on(s['enabled'])}</b>\n"
            f"• Offline after <b>{s['offline_minutes']} min</b>  (<code>/alerts set offline 15</code>)\n"
            f"• Disk ≥ <b>{s['disk_percent']}%</b>  (<code>/alerts set disk 85</code>)\n"
            f"• CPU ≥ <b>{s['cpu_percent']}%</b> for <b>{s['cpu_minutes']} min</b>  "
            f"(<code>/alerts set cpu 90</code>, <code>/alerts set cpuminutes 5</code>)\n"
            f"• RAM ≥ <b>{s['ram_percent']}%</b>  (<code>/alerts set ram 95</code>)\n"
            f"• Unfamiliar network: <b>{on(s['new_network'])}</b>\n"
            f"• Repeat the same alert at most every <b>{s['cooldown_hours']} h</b>  (<code>/alerts set cooldown 6</code>)"
        )
