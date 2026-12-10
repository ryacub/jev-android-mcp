"""Small, bounded ADB client used by MCP tools."""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock, RLock
from typing import Literal

from . import u2capture
from .models import Bounds
from .state import merge_windows

log = logging.getLogger(__name__)

LONG_PRESS_MS = 800


class AdbError(RuntimeError):
    """Raised when an ADB operation fails."""


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    details: str = ""


_DEVICE_LOCKS: dict[str, RLock] = {}
_DEVICE_LOCKS_GUARD = Lock()
_SENSITIVE_LOG_RE = re.compile(
    r"(?i)(\b(?:password|passcode|token|secret|authorization|cookie|api[_-]?key)\b\s*[:=]\s*)\S+"
)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)\S+")


class AdbClient:
    """Execute explicit ADB operations for one optional device serial."""

    def __init__(self, serial: str | None = None, adb_path: str = "adb") -> None:
        self.serial = serial
        self.adb_path = adb_path

    def _command(self, args: Sequence[str]) -> list[str]:
        command = [self.adb_path]
        if self.serial:
            command.extend(("-s", self.serial))
        command.extend(args)
        return command

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Serialize multi-command operations for this selected device."""

        if not self.serial:
            raise AdbError("An explicit device serial is required for Android operations")
        with _DEVICE_LOCKS_GUARD:
            lock = _DEVICE_LOCKS.setdefault(self.serial, RLock())
        with lock:
            yield

    def run(self, args: Sequence[str], timeout: float = 20.0) -> str:
        """Run a fixed ADB subcommand and return stdout."""

        try:
            completed = subprocess.run(
                self._command(args),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AdbError("adb was not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb timed out after {timeout:.1f}s: {' '.join(args)}") from exc

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise AdbError(f"adb {' '.join(args)} failed: {detail}")
        return completed.stdout

    @staticmethod
    def list_devices(adb_path: str = "adb") -> list[Device]:
        """List connected devices without selecting one first."""

        client = AdbClient(adb_path=adb_path)
        output = client.run(("devices", "-l"))
        devices: list[Device] = []
        for line in output.splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 2:
                devices.append(
                    Device(serial=fields[0], state=fields[1], details=" ".join(fields[2:]))
                )
        return devices

    @staticmethod
    def resolve_serial(serial: str | None = None, adb_path: str = "adb") -> str:
        """Select exactly one online device, never relying on implicit ADB selection."""

        devices = AdbClient.list_devices(adb_path)
        online = [device.serial for device in devices if device.state == "device"]
        if serial:
            if serial not in online:
                raise AdbError(f"Selected device is not online: {serial}")
            return serial
        if not online:
            raise AdbError("No online Android emulator/device is connected")
        if len(online) > 1:
            raise AdbError("Multiple online devices; pass serial explicitly")
        return online[0]

    def shell(self, *args: str, timeout: float = 20.0) -> str:
        """Run a specific shell subcommand supplied by trusted code."""

        # Send one quoted command string so Android's remote shell cannot reinterpret
        # untrusted values as operators or additional commands.
        return self.run(("shell", shlex.join(args)), timeout=timeout)

    def boot_completed(self) -> bool:
        return self.shell("getprop", "sys.boot_completed").strip() == "1"

    def installed_package(
        self, package: str, include_apk_sha256: bool = False
    ) -> dict[str, str | int | dict[str, str] | None] | None:
        """Read the current user's installed package version and optional APK hashes."""

        installed = self.shell("pm", "list", "packages", "--user", "current", package)
        if f"package:{package}" not in installed.splitlines():
            return None

        paths = self._apk_paths(package) if include_apk_sha256 else []
        dump = self.shell("dumpsys", "package", package)
        version_code = re.search(r"(?m)^\s*versionCode=(\d+)\b", dump)
        if not version_code:
            raise AdbError(f"Android did not report a version code for {package}")
        version_name = re.search(r"(?m)^[ \t]*versionName=([^\r\n]*)", dump)
        name = version_name[1].strip() if version_name else ""
        hashes = self._apk_hashes(paths) if paths else None
        if paths and paths != self._apk_paths(package):
            raise AdbError(f"The installed APK paths for {package} changed during preflight; retry")
        return {
            "version_code": int(version_code[1]),
            "version_name": name if name and name != "null" else None,
            "apk_sha256": hashes,
        }

    def _apk_paths(self, package: str) -> list[str]:
        output = self.shell("pm", "path", "--user", "current", package)
        paths = sorted(
            line.removeprefix("package:")
            for line in output.splitlines()
            if line.startswith("package:")
        )
        if not paths or any(
            not path.startswith("/") or not path.endswith(".apk") for path in paths
        ):
            raise AdbError(f"Android did not report valid APK paths for {package}")
        return paths

    def _apk_hashes(self, paths: list[str]) -> dict[str, str]:
        output = self.shell("sha256sum", *paths)
        hashes = {
            path: digest.lower()
            for digest, path in re.findall(r"(?m)^([a-fA-F0-9]{64}) [ *]([^\r\n]+)$", output)
        }
        filenames = [path.rsplit("/", 1)[-1] for path in paths]
        if set(hashes) != set(paths) or len(set(filenames)) != len(paths):
            raise AdbError("Android did not report an unambiguous SHA-256 for each installed APK")
        return {filename: hashes[path] for filename, path in zip(filenames, paths, strict=True)}

    def display_density(self) -> int:
        """Return the default display's effective density in DPI."""
        output = self.shell("wm", "density")
        densities = re.findall(r"(?:Physical|Override) density: ([1-9]\d*)", output)
        if not densities:
            raise AdbError("Android did not report the display density")
        return int(densities[-1])

    def start_accessibility_events(self) -> subprocess.Popen[bytes]:
        """Start a time-limited, screenshot-free stream of accessibility events."""
        try:
            return subprocess.Popen(
                self._command(
                    (
                        "shell",
                        "-T",
                        "timeout 15 sh -c 'echo JEV_EVENT_PID:$$; exec uiautomator events'",
                    )
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as exc:
            raise AdbError("Unable to start the Android accessibility event stream") from exc

    def activity_dump(self) -> str:
        """Return the activity manager task dump, which lists windowing modes."""

        return self.shell("dumpsys", "activity", "activities")

    def ui_probe(self) -> str | None:
        """Return a hash of the active window after the UI idles, or None without uiautomator2."""

        if not (self.serial and u2capture.enabled(self.serial)):
            return None
        with self.locked():
            try:
                return u2capture.idle_hash(self.serial)
            except RuntimeError as exc:
                raise AdbError(str(exc)) from exc

    def ui_hierarchy_xml(self, timeout: float = 30.0, exclude: Bounds | None = None) -> str:
        """Capture the active window's hierarchy plus same-app popups above it.

        `exclude` is the picture-in-picture task's bounds, which are not merged.
        """

        deadline = time.monotonic() + timeout

        def remaining() -> float:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise AdbError(f"UI hierarchy capture exceeded {timeout:.1f}s")
            return seconds

        with self.locked():
            if self.serial and u2capture.enabled(self.serial):
                try:
                    return u2capture.capture(self.serial, exclude)
                except RuntimeError as exc:
                    log.warning("%s; falling back to the stock uiautomator dump", exc)
            if self.serial:
                # The stock dump needs the device's only UiAutomation connection.
                u2capture.release(self.serial)
            # /dev/tty keeps the capture in stdout and avoids stale files plus three
            # additional shell round trips. It also makes the benchmark measure
            # observation latency rather than emulator storage housekeeping.
            try:
                windows = self.run(
                    ("exec-out", "uiautomator", "dump", "--windows", "/dev/tty"),
                    timeout=remaining(),
                )
            except AdbError:
                windows = ""
            start = windows.find("<displays")
            end = windows.rfind("</displays>")
            if start >= 0 and end >= 0:
                merged = merge_windows(windows[start : end + len("</displays>")], exclude)
                if merged is not None:
                    return merged
            output = self.run(("exec-out", "uiautomator", "dump", "/dev/tty"), timeout=remaining())
            start = output.find("<hierarchy")
            end = output.rfind("</hierarchy>")
            if start < 0 or end < 0:
                raise AdbError("UIAutomator returned no hierarchy XML")
            return output[start : end + len("</hierarchy>")]

    def launch(self, package: str, activity: str | None = None) -> str:
        """Launch a package or explicit activity."""

        with self.locked():
            if activity:
                component = f"{package}/{activity}"
                return self.shell("am", "start", "-n", component)

            resolved = self.shell(
                "cmd",
                "package",
                "resolve-activity",
                "--brief",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                package,
            )
            component = next(
                (line.strip() for line in reversed(resolved.splitlines()) if "/" in line), ""
            )
            if not component:
                raise AdbError(f"No launcher activity found for {package}")
            return self.shell("am", "start", "-n", component)

    def clear_app_data(self, package: str) -> str:
        """Clear one app's data; callers must explicitly request this operation."""

        with self.locked():
            return self.shell("pm", "clear", package)

    def tap(self, x: int, y: int) -> str:
        """Tap one coordinate on the selected device."""

        with self.locked():
            return self.shell("input", "tap", str(x), str(y))

    def long_press(self, x: int, y: int) -> str:
        """Hold one coordinate long enough for Android to report a long click."""

        return self.swipe(x, y, x, y, LONG_PRESS_MS)

    def type_text(self, text: str) -> str:
        """Type text without putting the text in a command log or exception."""

        if not text:
            raise AdbError("TYPE_TEXT requires non-empty text")
        with self.locked():
            try:
                return self.shell("input", "text", text)
            except AdbError:
                raise AdbError("adb input text failed") from None

    def press_enter(self) -> str:
        """Send Enter to the currently focused Android control."""

        with self.locked():
            return self.shell("input", "keyevent", "KEYCODE_ENTER")

    def press_keys(self, keycode: str, repeat: int) -> str:
        """Send one key event code one or more times in a single input command."""

        with self.locked():
            return self.shell("input", "keyevent", *([keycode] * repeat))

    def open_uri(self, uri: str, package: str) -> str:
        """Start a VIEW intent for a URI that only the given package can receive."""

        with self.locked():
            return self.shell(
                "am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", uri, "-p", package
            )

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> str:
        """Swipe between two coordinates on the selected device."""

        with self.locked():
            return self.shell(
                "input",
                "swipe",
                str(x1),
                str(y1),
                str(x2),
                str(y2),
                str(duration_ms),
            )

    def run_script(self, commands: list[list[str]], timeout: float) -> str:
        """Run trusted commands in one remote shell, so their timing stays intact."""

        with self.locked():
            script = " ; ".join(shlex.join(command) for command in commands)
            return self.run(("shell", script), timeout=timeout)

    def back(self) -> str:
        """Send Android back to the selected device."""

        with self.locked():
            return self.shell("input", "keyevent", "KEYCODE_BACK")

    def home(self) -> str:
        """Send Android Home to the selected device."""

        with self.locked():
            return self.shell("input", "keyevent", "KEYCODE_HOME")

    def rotate(self, orientation: Literal["portrait", "landscape"]) -> str:
        """Set a fixed emulator orientation without relying on screenshots."""

        user_rotation = "0" if orientation == "portrait" else "1"
        with self.locked():
            self.shell("settings", "put", "system", "accelerometer_rotation", "0")
            return self.shell("settings", "put", "system", "user_rotation", user_rotation)

    def screenshot_png(self) -> bytes:
        """Return the screen as PNG bytes. The caller keeps them off the model."""

        with self.locked():
            try:
                completed = subprocess.run(
                    self._command(("exec-out", "screencap", "-p")),
                    capture_output=True,
                    timeout=30.0,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise AdbError("adb was not found on PATH") from exc
            except subprocess.TimeoutExpired as exc:
                raise AdbError("adb screencap timed out") from exc
        if completed.returncode != 0:
            detail = completed.stderr.decode(errors="replace").strip()
            raise AdbError(f"adb screencap failed: {detail}")
        return bytes(completed.stdout)

    def device_time(self) -> str:
        """Return the device clock as epoch seconds, the marker for `crash_log`."""

        stamp = self.shell("date", "+%s.%N", timeout=10.0).strip()
        if not re.fullmatch(r"\d+\.\d+", stamp):
            raise AdbError(f"Unexpected device time: {stamp[:40]}")
        return stamp[: stamp.index(".") + 4]

    def crash_log(self, since: str) -> str:
        """Return crash-buffer and ActivityManager error lines logged since `since`."""

        if not re.fullmatch(r"\d+\.\d+", since):
            raise AdbError("since must be a device_time() value")
        output = self.run(
            (
                "logcat",
                "-b",
                "crash",
                "-b",
                "system",
                "-d",
                "-T",
                since,
                "AndroidRuntime:E",
                "ActivityManager:E",
                "*:S",
            ),
            timeout=30.0,
        )
        output = _SENSITIVE_LOG_RE.sub(r"\1[REDACTED]", output)
        return _BEARER_RE.sub(r"\1[REDACTED]", output)

    def logcat(self, package: str, lines: int = 100) -> str:
        """Return a bounded logcat tail for the target package process."""

        bounded_lines = max(1, min(lines, 1000))
        pid = self.shell("pidof", package, timeout=10.0).strip().split()
        if not pid:
            return ""
        output = self.run(("logcat", "--pid", pid[0], "-d", "-t", str(bounded_lines)), timeout=30.0)
        output = _SENSITIVE_LOG_RE.sub(r"\1[REDACTED]", output)
        return _BEARER_RE.sub(r"\1[REDACTED]", output)
