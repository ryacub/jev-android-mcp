"""Find app crashes and ANRs in the device logs and the foreground activity."""

from __future__ import annotations

import re
from collections.abc import Collection

MAX_CRASHES = 3
MAX_ENTRY_CHARS = 400
CRASH_ACTIVITY = "CrashActivity"
CRASH_SCREEN_TEXT = "Whoops!"
LAUNCHER_PACKAGES = {"com.google.android.apps.nexuslauncher", "com.android.launcher3"}

_LINE = re.compile(r"^\S+\s+\S+\s+\d+\s+\d+\s+[A-Z]\s+(?P<tag>[^:]+?)\s*:\s?(?P<text>.*)$")
_PROCESS = re.compile(r"^Process:\s*(?P<package>[\w.]+)")
_ANR = re.compile(r"ANR in (?P<package>[\w.]+)(?: \((?P<where>[^)]*)\))?")
_RESUMED = re.compile(r"(?:top)?ResumedActivity\S*\s*[:=]?.*?\s(?P<component>[\w.]+/\S+)")


def _entry(package: str, exception: str, first_frame: str) -> dict[str, str]:
    """Build one entry whose JSON form stays within MAX_ENTRY_CHARS."""

    return {
        "package": package[:80],
        "exception": exception.strip()[:240],
        "first_frame": first_frame.strip()[:80],
    }


def parse_crashes(logcat: str, packages: Collection[str]) -> list[dict[str, str]]:
    """Return up to three FATAL EXCEPTION or ANR entries for the given packages."""

    found: list[dict[str, str]] = []
    block: dict[str, str] | None = None
    for raw in logcat.splitlines():
        match = _LINE.match(raw)
        if match is None:
            continue
        tag, text = match["tag"], match["text"]
        if tag == "ActivityManager" and (anr := _ANR.search(text)):
            if anr["package"] in packages:
                reason = f" ({anr['where']})" if anr["where"] else ""
                found.append(_entry(anr["package"], f"ANR in {anr['package']}{reason}", ""))
            continue
        if tag != "AndroidRuntime":
            continue
        if text.startswith("FATAL EXCEPTION"):
            block = {"package": "", "exception": "", "first_frame": ""}
            continue
        if block is None:
            continue
        if process := _PROCESS.match(text):
            block["package"] = process["package"]
        elif text.lstrip().startswith("at "):
            if not block["first_frame"]:
                block["first_frame"] = text.strip()[3:]
                if block["package"] in packages:
                    found.append(_entry(**block))
                block = None
        elif text.strip() and not block["exception"]:
            block["exception"] = text
    unique: list[dict[str, str]] = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique[:MAX_CRASHES]


def crash_activity_entry(activity_dump: str, packages: Collection[str]) -> dict[str, str] | None:
    """Return an entry when the resumed activity is the app's own crash screen."""

    for line in activity_dump.splitlines():
        if "ResumedActivity" not in line:
            continue
        match = _RESUMED.search(line)
        if match is None:
            continue
        package, _, activity = match["component"].partition("/")
        if package in packages and CRASH_ACTIVITY in activity:
            return _entry(package, f"The app crash screen ({activity.lstrip('.')}) is showing", "")
    return None
