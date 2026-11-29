"""
PC Remote Sentinel — Scheduled Actions

Pure parsing/timing logic plus a small JSON store. The bot runs the loop and
executes due actions through the normal agent client.

Syntax (after "/schedule add"):
    <pc|all|this> <HH:MM> [daily|weekdays|weekends|mon,wed,fri] <action>
    <pc|all|this> every <N>m|<N>h <action>

PC names with spaces go in quotes:  /schedule add "Kids PC" 23:00 weekdays shutdown
"""

import json
import os
import secrets
import shlex
import threading
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# action -> (required permission, human label)
ACTIONS: Dict[str, Tuple[str, str]] = {
    "shutdown": ("can_power", "Shut down (60 s warning)"),
    "restart": ("can_power", "Restart (60 s warning)"),
    "sleep": ("can_power", "Sleep"),
    "lock": ("can_power", "Lock"),
    "monitor_off": ("can_power", "Monitors off"),
    "screenshot": ("can_screen", "Screenshot to chat"),
    "webcam": ("can_webcam", "Webcam photo to chat"),
}
ACTION_ALIASES = {"monitoroff": "monitor_off", "screen": "screenshot", "shot": "screenshot",
                  "reboot": "restart", "off": "shutdown", "photo": "webcam"}

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_SETS = {"daily": list(range(7)), "everyday": list(range(7)), "weekdays": [0, 1, 2, 3, 4],
            "weekends": [5, 6], "weekend": [5, 6]}
MIN_INTERVAL_MINUTES = 5
MAX_SCHEDULES = 50
LATE_GRACE_SECONDS = 300   # bot was down: run if at most this late, otherwise skip to the next slot


def get_timezone() -> Optional[tzinfo]:
    """SCHEDULE_TZ (IANA name, e.g. Africa/Accra). None = the bot host's local time."""
    name = os.getenv("SCHEDULE_TZ", "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def now_local(tz: Optional[tzinfo] = None) -> datetime:
    tz = tz if tz is not None else get_timezone()
    return datetime.now(tz) if tz else datetime.now().astimezone()


def _parse_days(token: str) -> Optional[List[int]]:
    token = token.lower()
    if token in DAY_SETS:
        return DAY_SETS[token]
    parts = [p.strip()[:3] for p in token.split(",") if p.strip()]
    if parts and all(p in DAY_NAMES for p in parts):
        return sorted({DAY_NAMES.index(p) for p in parts})
    return None


def _parse_interval(token: str) -> int:
    token = token.lower().strip()
    if len(token) < 2 or token[-1] not in "mh" or not token[:-1].isdigit():
        raise ValueError("Interval must look like 30m or 2h.")
    minutes = int(token[:-1]) * (60 if token[-1] == "h" else 1)
    if minutes < MIN_INTERVAL_MINUTES:
        raise ValueError(f"Minimum interval is {MIN_INTERVAL_MINUTES} minutes.")
    if minutes > 7 * 24 * 60:
        raise ValueError("Maximum interval is 7 days.")
    return minutes


def _parse_time(token: str) -> str:
    try:
        hh, mm = token.split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError):
        raise ValueError("Time must be HH:MM (24-hour), e.g. 23:00.")
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("Time must be HH:MM (24-hour), e.g. 23:00.")
    return f"{h:02d}:{m:02d}"


def parse_schedule(text_args: List[str]) -> Dict[str, Any]:
    """
    Parse the tokens after "/schedule add". Returns a partial schedule:
    {"pc_ref", "kind", "time"|"every_minutes", "days", "action"}.
    """
    try:
        tokens = shlex.split(" ".join(text_args))
    except ValueError:
        raise ValueError("Unbalanced quotes in PC name.")
    if len(tokens) < 3:
        raise ValueError("Usage: /schedule add <pc|all|this> <HH:MM> [weekdays] <action>")
    pc_ref, rest = tokens[0], tokens[1:]
    action = ACTION_ALIASES.get(rest[-1].lower(), rest[-1].lower())
    if action not in ACTIONS:
        raise ValueError(f"Unknown action '{rest[-1]}'. Choose: {', '.join(ACTIONS)}")
    middle = rest[:-1]
    sched: Dict[str, Any] = {"pc_ref": pc_ref, "action": action}
    if middle and middle[0].lower() == "every":
        if len(middle) != 2:
            raise ValueError("Usage: /schedule add <pc> every 30m <action>")
        sched.update(kind="interval", every_minutes=_parse_interval(middle[1]))
        return sched
    if not middle:
        raise ValueError("Missing time, e.g. 23:00.")
    sched.update(kind="daily", time=_parse_time(middle[0]), days=list(range(7)))
    if len(middle) == 2:
        days = _parse_days(middle[1])
        if days is None:
            raise ValueError("Days must be daily, weekdays, weekends or a list like mon,wed,fri.")
        sched["days"] = days
    elif len(middle) > 2:
        raise ValueError("Too many words. Example: /schedule add all 23:00 weekdays shutdown")
    return sched


def compute_next_run(sched: Dict[str, Any], after: datetime) -> datetime:
    """Next run strictly after ``after`` (an aware datetime in the schedule timezone)."""
    if sched["kind"] == "interval":
        last = sched.get("last_run")
        base = datetime.fromtimestamp(last, after.tzinfo) if last else after
        nxt = base + timedelta(minutes=sched["every_minutes"])
        return nxt if nxt > after else after + timedelta(minutes=sched["every_minutes"])
    h, m = map(int, sched["time"].split(":"))
    days = sched.get("days") or list(range(7))
    candidate = after.replace(hour=h, minute=m, second=0, microsecond=0)
    for _ in range(8):
        if candidate > after and candidate.weekday() in days:
            return candidate
        candidate = (candidate + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0)
    return candidate


def describe(sched: Dict[str, Any]) -> str:
    action = ACTIONS.get(sched["action"], ("", sched["action"]))[1]
    target = "all PCs" if sched["pc"] == "*" else sched.get("pc_label") or sched["pc"]
    if sched["kind"] == "interval":
        mins = sched["every_minutes"]
        when = f"every {mins // 60} h" if mins % 60 == 0 else f"every {mins} min"
    else:
        days = sched.get("days") or list(range(7))
        if days == list(range(7)):
            dtext = "daily"
        elif days == [0, 1, 2, 3, 4]:
            dtext = "weekdays"
        elif days == [5, 6]:
            dtext = "weekends"
        else:
            dtext = ",".join(DAY_NAMES[d] for d in days)
        when = f"{sched['time']} {dtext}"
    return f"{action} — {target} — {when}"


class ScheduleStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.items: List[Dict[str, Any]] = []
        self.load()

    def load(self):
        try:
            if self.path.exists():
                self.items = json.loads(self.path.read_text(encoding="utf-8")).get("schedules", [])
        except Exception:
            self.items = []

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"schedules": self.items}, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    def add(self, sched: Dict[str, Any], now: datetime) -> Dict[str, Any]:
        if len(self.items) >= MAX_SCHEDULES:
            raise ValueError(f"Limit of {MAX_SCHEDULES} schedules reached.")
        sched = dict(sched)
        sched.setdefault("id", secrets.token_hex(3))
        sched.setdefault("paused", False)
        sched["last_run"] = None
        sched["next_run"] = compute_next_run(sched, now).timestamp()
        self.items.append(sched)
        self.save()
        return sched

    def get(self, sid: str) -> Optional[Dict[str, Any]]:
        return next((s for s in self.items if s["id"] == sid), None)

    def remove(self, sid: str) -> bool:
        before = len(self.items)
        self.items = [s for s in self.items if s["id"] != sid]
        if len(self.items) != before:
            self.save()
            return True
        return False

    def toggle(self, sid: str, now: datetime) -> Optional[bool]:
        s = self.get(sid)
        if not s:
            return None
        s["paused"] = not s.get("paused")
        if not s["paused"]:
            s["next_run"] = compute_next_run(s, now).timestamp()
        self.save()
        return s["paused"]

    def visible_to(self, user_id: int, is_owner: bool) -> List[Dict[str, Any]]:
        return [s for s in self.items if is_owner or s.get("created_by") == user_id]

    def take_due(self, now: datetime) -> List[Dict[str, Any]]:
        """Return schedules due now and advance them. Skips (without running) slots missed by > grace."""
        due, changed = [], False
        ts = now.timestamp()
        for s in self.items:
            if s.get("paused") or not s.get("next_run"):
                continue
            if s["next_run"] <= ts:
                late = ts - s["next_run"]
                if late <= LATE_GRACE_SECONDS:
                    due.append(s)
                    s["last_run"] = ts
                s["next_run"] = compute_next_run(s, now).timestamp()
                changed = True
        if changed:
            self.save()
        return due
