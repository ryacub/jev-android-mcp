"""Local stdio MCP server for bounded Android emulator operations."""

from __future__ import annotations

import functools
import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any, Literal, TypeVar

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from jev_android_mcp import crash as crash_module
from jev_android_mcp import screenshot as screenshot_module
from jev_android_mcp import steps as steps_module
from jev_android_mcp.adb import AdbClient, AdbError
from jev_android_mcp.agent import completion_oracle_for_goal, run_jev
from jev_android_mcp.gesture import plan_gesture
from jev_android_mcp.models import Action, Observation, UiNode
from jev_android_mcp.state import parse_observation, pinned_window, recents_card_labels
from jev_android_mcp.toast import capture_toast

LOGGER = logging.getLogger(__name__)
PACKAGE_ENV = "ANDROID_APP_PACKAGE"
SYSTEM_PACKAGES = {
    "android",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.systemui",
    "com.android.documentsui",
    "com.google.android.documentsui",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
    "com.google.android.apps.nexuslauncher",
    "com.android.launcher3",
}
# The first tap opens the system PiP menu, whose full-screen button sits at the
# window center and hides after a few seconds. The gap must exceed the double-tap
# timeout, or the system reads a resize gesture.
PIP_MENU_DELAY_SECONDS = 0.6
# AOSP phone PiP places the center of its 48 dp close button 24 dp from the corner.
PIP_CLOSE_INSET_DP = 24
SCREEN_TEXT_CHARS = 160
SCREEN_TEXT_ITEMS = 80
SCROLL_DIRECTIONS = {"up", "down", "left", "right"}
DEFAULT_DRAG_MS = 800
MIN_DRAG_MS = 100
MAX_DRAG_MS = 5000
KEYS = {
    "SPACE",
    "TAB",
    "ESCAPE",
    "DEL",
    "FORWARD_DEL",
    "MOVE_HOME",
    "MOVE_END",
    "PAGE_UP",
    "PAGE_DOWN",
    "DPAD_UP",
    "DPAD_DOWN",
    "DPAD_LEFT",
    "DPAD_RIGHT",
    "DPAD_CENTER",
    "MEDIA_PLAY_PAUSE",
    "MEDIA_NEXT",
    "MEDIA_PREVIOUS",
    "MEDIA_FAST_FORWARD",
    "MEDIA_REWIND",
}
MAX_KEY_REPEAT = 50
URI_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s]+")
MAX_URI_CHARS = 2048
MAX_WAIT_SECONDS = 120.0
WAIT_POLL_SECONDS = 1.0
Detail = Literal["compact", "full"]
PACKAGE_PATTERN = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+$")

mcp = MCPServer(
    "Jev Android MCP",
    instructions=(
        "Use android_observe before android_act. Actions are bound to one "
        "observation ID. android_act supports long press, Enter, Home, fixed "
        "portrait/landscape rotation, four-way scroll, drags on sliders and "
        "scrollable nodes, multi-step gestures that also cover video surfaces, "
        "Recents, task-card swipes, "
        "and picture-in-picture expand and close. android_press_key, android_open_uri, "
        "and android_wait_for cover keys, "
        "deep links, and waits. Observations are compact unless detail='full'. "
        "android_reset clears the configured app data and requires confirm=true. "
        "The server uses UIAutomator state only; screenshots are not captured or sent to models."
    ),
)
_OBSERVATIONS: dict[str, Observation] = {}

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
MUTATING = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


def _observation_payload(observation: Any) -> dict[str, Any]:
    return observation.model_dump(mode="json")


def _compact(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop the node tree; keep actions and the visible text a caller reads."""

    screen_text: list[str] = []
    seen: set[str] = set()
    for node in payload["nodes"]:
        if node["password"]:
            continue
        for value in (node["text"], node["content_description"]):
            value = value.strip()
            if value and value not in seen:
                seen.add(value)
                screen_text.append(value[:SCREEN_TEXT_CHARS])
    compact = {key: value for key, value in payload.items() if key != "nodes"}
    compact["actions"] = [
        {"id": action["id"], "operation": action["operation"], "label": action["label"]}
        for action in payload["actions"]
    ]
    compact["screen_text"] = screen_text[:SCREEN_TEXT_ITEMS]
    return compact


def _shape(payload: dict[str, Any] | None, detail: Detail) -> dict[str, Any] | None:
    if payload is None or detail == "full":
        return payload
    return _compact(payload)


def _has_text(payload: dict[str, Any], needle: str) -> bool:
    return any(
        needle in f"{node['text']} {node['content_description']}".casefold()
        for node in payload["nodes"]
        if not node["password"]
    )


def _configured_packages() -> list[str]:
    packages = [entry.strip() for entry in os.environ.get(PACKAGE_ENV, "").split(",")]
    invalid = [package for package in packages if not PACKAGE_PATTERN.fullmatch(package)]
    if invalid:
        raise ValueError(
            f"{PACKAGE_ENV} must be a comma-separated list of valid Android package names; "
            f"invalid entries: {invalid}"
        )
    return packages


def _configured_package() -> str:
    return _configured_packages()[0]


def _allowed_packages() -> set[str]:
    return set(_configured_packages())


class BoundaryError(AdbError):
    """The foreground package is outside the configured list."""


def _check_boundary(observation: Observation) -> Observation:
    if observation.package not in _allowed_packages() | SYSTEM_PACKAGES:
        raise BoundaryError(
            f"Foreground package {observation.package} is not in {PACKAGE_ENV} "
            f"({', '.join(_configured_packages())}). "
            f"Add it to {PACKAGE_ENV} and restart the server."
        )
    return observation


Tool = TypeVar("Tool", bound=Callable[..., Any])


def _report_failures(tool: Tool) -> Tool:
    """Return expected failures as ToolError, because MCP hides the text of any other exception."""

    @functools.wraps(tool)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return tool(*args, **kwargs)
        except (AdbError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper  # type: ignore[return-value]


def _remember(observation: Observation) -> Observation:
    _OBSERVATIONS[observation.serial] = observation
    return observation


def _validate_package(package: str) -> str:
    if not PACKAGE_PATTERN.fullmatch(package) or package not in _allowed_packages():
        raise ValueError(
            f"Package {package} is not in {PACKAGE_ENV} ({', '.join(_configured_packages())})"
        )
    return package


def _allowed_pinned_window(client: AdbClient):
    try:
        pinned = pinned_window(client.activity_dump())
    except AdbError as exc:
        LOGGER.warning("Unable to read pinned windows: %s", exc)
        return None
    return pinned if pinned and pinned[0] in _allowed_packages() else None


def _client(serial: str | None) -> AdbClient:
    return AdbClient(AdbClient.resolve_serial(serial))


@mcp.tool(annotations=READ_ONLY)
@_report_failures
def device_list() -> list[dict[str, str]]:
    """List connected Android devices and their connection state."""

    return [device.__dict__ for device in AdbClient.list_devices()]


@mcp.tool(annotations=READ_ONLY)
@_report_failures
def android_preflight(
    serial: str | None = None,
    package: str | None = None,
    include_apk_sha256: bool = False,
) -> dict[str, Any]:
    """Check boot readiness and the installed build for an allowed Android app.

    Set include_apk_sha256 to hash base and split APKs on the device.
    """

    package = _validate_package(package or _configured_package())
    client = _client(serial)
    boot_completed = client.boot_completed()
    installed = client.installed_package(package, include_apk_sha256) if boot_completed else None

    if not boot_completed:
        status = "booting"
    elif installed is None:
        status = "package_missing"
    else:
        status = "ready"

    return {
        "serial": client.serial,
        "package": package,
        "status": status,
        "boot_completed": boot_completed,
        "installed": installed is not None if boot_completed else None,
        **(installed or {"version_code": None, "version_name": None, "apk_sha256": None}),
    }


def _observe(serial: str | None = None) -> dict[str, Any]:
    client = _client(serial)
    capture_started = time.perf_counter()
    pinned = _allowed_pinned_window(client)
    xml = client.ui_hierarchy_xml(exclude=pinned[1] if pinned else None)
    capture_ms = round((time.perf_counter() - capture_started) * 1000)
    parse_started = time.perf_counter()
    observation = parse_observation(xml, client.serial or "unknown", pinned=pinned)
    parse_ms = round((time.perf_counter() - parse_started) * 1000)
    _check_boundary(observation)
    return _observation_payload(_remember(observation)) | {
        "_timings_ms": {"capture_ms": capture_ms, "parse_ms": parse_ms}
    }


@mcp.tool(annotations=READ_ONLY)
@_report_failures
def android_observe(serial: str | None = None, detail: Detail = "compact") -> dict[str, Any]:
    """Read the current UIAutomator hierarchy without taking a screenshot.

    detail="compact" returns actions and visible text; "full" adds every node.
    """

    payload = _observe(serial)
    return payload if detail == "full" else _compact(payload)


def _cached(client: AdbClient, observation_id: str) -> Observation:
    cached = _OBSERVATIONS.get(client.serial or "")
    if cached is None or cached.observation_id != observation_id:
        raise ValueError("Observation is stale or was not created by android_observe")
    return cached


def _settle(client: AdbClient, wait_seconds: float) -> dict[str, Any] | None:
    if not 0.0 <= wait_seconds <= 5.0:
        raise ValueError("wait_seconds must be between 0 and 5")
    if wait_seconds:
        time.sleep(wait_seconds)
    next_state = _next_observation(client)
    if next_state:
        next_state.pop("_timings_ms", None)
    return next_state


def _find_action(observation: Observation, action_id: str) -> Action:
    for action in observation.actions:
        if action.id == action_id:
            return action
    raise ValueError("Action is not present in the supplied observation")


def _find_node(observation: Observation, node_id: str | None):
    if node_id is None:
        return None
    for node in observation.nodes:
        if node.id == node_id:
            return node
    raise ValueError("Action node is not present in the supplied observation")


def _next_observation(client: AdbClient) -> dict[str, Any] | None:
    try:
        capture_started = time.perf_counter()
        pinned = _allowed_pinned_window(client)
        xml = client.ui_hierarchy_xml(exclude=pinned[1] if pinned else None)
        capture_ms = round((time.perf_counter() - capture_started) * 1000)
        parse_started = time.perf_counter()
        observation = parse_observation(xml, client.serial or "unknown", pinned=pinned)
        parse_ms = round((time.perf_counter() - parse_started) * 1000)
        _check_boundary(observation)
    except AdbError as exc:
        LOGGER.warning("Unable to capture post-action observation: %s", exc)
        return None
    return _observation_payload(_remember(observation)) | {
        "_timings_ms": {"capture_ms": capture_ms, "parse_ms": parse_ms}
    }


class _CrashWatch:
    """Notice a crash or ANR of a configured app during one run.

    The start marker costs one `date` call. Each check reads the crash log once
    and the activity dump once, so call it at the end of a run, after a failure,
    or when the screen suggests a crash.
    """

    def __init__(self, client: AdbClient) -> None:
        self.client = client
        self.crashes: list[dict[str, str]] = []
        try:
            self.since: str | None = client.device_time()
        except AdbError as exc:
            LOGGER.warning("Crash detection has no start marker: %s", exc)
            self.since = None

    def check(self) -> bool:
        packages = _allowed_packages()
        found: list[dict[str, str]] = []
        if self.since is not None:
            try:
                found = crash_module.parse_crashes(self.client.crash_log(self.since), packages)
            except AdbError as exc:
                LOGGER.warning("Unable to read the crash log: %s", exc)
        try:
            screen = crash_module.crash_activity_entry(self.client.activity_dump(), packages)
        except AdbError:
            screen = None
        if screen is not None and len(found) < crash_module.MAX_CRASHES:
            found.append(screen)
        self.crashes = found
        return bool(found)

    @staticmethod
    def suspicious(observation: Observation) -> bool:
        """Return whether the screen is the crash screen or the launcher after the app left."""

        return (
            observation.package in crash_module.LAUNCHER_PACKAGES
            or crash_module.CRASH_SCREEN_TEXT in steps_module.visible_labels(observation)
        )

    def summary(self) -> str:
        return "; ".join(c["exception"] for c in self.crashes)


class _Session:
    """One run's capture state: the pinned-window check and the last idle probe.

    The pinned-window dumpsys costs about 75 ms, so a run checks it once and again
    only after a step that can change it. The probe hash lets a settle compare
    screens with one active-window dump instead of a full capture.
    """

    def __init__(self, client: AdbClient) -> None:
        self.client = client
        self._pinned: Any = None
        self._pinned_known = False
        self.probe: str | None = None
        self.note: dict[str, Any] | None = None

    def invalidate_pinned(self) -> None:
        self._pinned_known = False

    def capture(self) -> Observation:
        if not self._pinned_known:
            self._pinned = _allowed_pinned_window(self.client)
            self._pinned_known = True
        pinned = self._pinned
        xml = self.client.ui_hierarchy_xml(exclude=pinned[1] if pinned else None)
        return parse_observation(xml, self.client.serial or "unknown", pinned=pinned)

    def capture_checked(self) -> Observation:
        observation = self.capture()
        _accept(observation)
        return observation

    def begin(self) -> None:
        """Take the pre-action probe unless the last settle left a current one."""

        if self.probe is None:
            try:
                self.probe = self.client.ui_probe()
            except AdbError:
                self.probe = None

    def after_swipe(self) -> Observation:
        """Wait for the fling to end, then take one full capture.

        A scroll needs no change check: the caller compares the two captures.
        """

        try:
            idle = self.client.ui_probe()
        except AdbError:
            idle = None
        if idle is None:
            time.sleep(0.3)
        self.probe = None
        return self.capture_checked()

    def settle(
        self, before: Observation, timeout: float | None = None
    ) -> tuple[Observation, str]:
        """Wait for the screen to change and hold still, then return one full capture."""

        timeout = steps_module.SETTLE_TIMEOUT_SECONDS if timeout is None else timeout

        if self.probe is not None:
            try:
                probe, status = steps_module.settle_fast(
                    lambda: self.client.ui_probe() or "",
                    self.probe,
                    timeout=timeout,
                )
            except AdbError:
                self.probe = None
            else:
                self.probe = probe
                return self.capture_checked(), status
        return steps_module.settle(
            self.capture,
            _accept,
            before.fingerprint,
            timeout=timeout,
            poll=steps_module.SETTLE_POLL_SECONDS,
        )


def _accept(observation: Observation) -> None:
    _check_boundary(observation)
    _remember(observation)


def _settled_payload(session: _Session, before: Observation) -> dict[str, Any] | None:
    try:
        observation, _ = session.settle(before)
    except AdbError as exc:
        LOGGER.warning("Unable to capture post-action observation: %s", exc)
        return None
    return _observation_payload(observation)


def _dismiss_pip(client: AdbClient, node: UiNode) -> None:
    if _allowed_pinned_window(client) != (node.package, node.bounds):
        raise ValueError("Picture-in-picture window changed; observe again")
    inset = round(PIP_CLOSE_INSET_DP * client.display_density() / 160)
    client.tap(
        (node.bounds.left + node.bounds.right) // 2,
        (node.bounds.top + node.bounds.bottom) // 2,
    )
    time.sleep(PIP_MENU_DELAY_SECONDS)
    pinned = _allowed_pinned_window(client)
    if pinned is None or pinned[0] != node.package:
        return
    bounds = pinned[1]
    if bounds.right - bounds.left < 2 * inset or bounds.bottom - bounds.top < 2 * inset:
        raise ValueError("Picture-in-picture window is too small to locate the close control")
    client.tap(bounds.right - inset, bounds.top + inset)


def _swipe_away_task(client: AdbClient, cached: Observation, node: UiNode) -> None:
    current = parse_observation(client.ui_hierarchy_xml(), cached.serial)
    label = recents_card_labels(cached.nodes)[node.id]
    current_labels = recents_card_labels(current.nodes)
    if current.package != cached.package or not any(
        card.path == node.path
        and card.bounds == node.bounds
        and current_labels.get(card.id) == label
        for card in current.nodes
    ):
        raise ValueError("Recents card changed; observe again")
    x = (node.bounds.left + node.bounds.right) // 2
    y = (node.bounds.top + node.bounds.bottom) // 2
    client.swipe(x, y, x, 5)


def _point_in(node: UiNode, fraction: list[float]) -> tuple[int, int]:
    """Map [x, y] fractions of a node's bounds to a pixel inside those bounds."""

    bounds = node.bounds
    x = bounds.left + round(fraction[0] * (bounds.right - bounds.left - 1))
    y = bounds.top + round(fraction[1] * (bounds.bottom - bounds.top - 1))
    return x, y


def _perform(
    client: AdbClient,
    cached: Observation,
    action: Action,
    node: UiNode | None,
    text: str | None = None,
    scroll_direction: str = "up",
    drag_from: list[float] | None = None,
    drag_to: list[float] | None = None,
    drag_ms: int = DEFAULT_DRAG_MS,
    gesture: list[dict[str, Any]] | None = None,
    toast_timeout_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Send the input for one action of an observation; return a captured toast, if any."""

    toast = None
    if action.operation in {"TAP", "LONG_PRESS"}:
        if node is None:
            raise ValueError(f"{action.operation} action has no node")
        x = (node.bounds.left + node.bounds.right) // 2
        y = (node.bounds.top + node.bounds.bottom) // 2
        send = client.tap if action.operation == "TAP" else client.long_press
        if toast_timeout_seconds is None:
            send(x, y)
        else:
            if node.package not in _allowed_packages():
                raise ValueError("Toast capture requires an action on a configured app")
            toast = capture_toast(client, node.package, lambda: send(x, y), toast_timeout_seconds)
    elif action.operation == "EXPAND_PIP":
        if node is None:
            raise ValueError("EXPAND_PIP action has no node")
        x = (node.bounds.left + node.bounds.right) // 2
        y = (node.bounds.top + node.bounds.bottom) // 2
        client.tap(x, y)
        time.sleep(PIP_MENU_DELAY_SECONDS)
        if _allowed_pinned_window(client) is not None:
            client.tap(x, y)
    elif action.operation == "DISMISS_PIP":
        if node is None:
            raise ValueError("DISMISS_PIP action has no node")
        _dismiss_pip(client, node)
    elif action.operation == "SWIPE_AWAY_TASK":
        if node is None:
            raise ValueError("SWIPE_AWAY_TASK action has no node")
        _swipe_away_task(client, cached, node)
    elif action.operation == "TYPE_TEXT":
        if text is None:
            raise ValueError("TYPE_TEXT requires text")
        client.type_text(text)
    elif action.operation == "SCROLL":
        if node is None:
            raise ValueError("SCROLL action has no node")
        x = (node.bounds.left + node.bounds.right) // 2
        y = (node.bounds.top + node.bounds.bottom) // 2
        top = node.bounds.top + max(1, (node.bounds.bottom - node.bounds.top) // 5)
        bottom = node.bounds.bottom - max(1, (node.bounds.bottom - node.bounds.top) // 5)
        left = node.bounds.left + max(1, (node.bounds.right - node.bounds.left) // 5)
        right = node.bounds.right - max(1, (node.bounds.right - node.bounds.left) // 5)
        if scroll_direction == "up":
            client.swipe(x, bottom, x, top)
        elif scroll_direction == "down":
            client.swipe(x, top, x, bottom)
        elif scroll_direction == "left":
            client.swipe(right, y, left, y)
        else:
            client.swipe(left, y, right, y)
    elif action.operation == "DRAG":
        if node is None:
            raise ValueError("DRAG action has no node")
        if drag_from is None or drag_to is None:
            raise ValueError("DRAG requires drag_from and drag_to")
        client.swipe(*_point_in(node, drag_from), *_point_in(node, drag_to), drag_ms)
    elif action.operation == "GESTURE":
        if node is None:
            raise ValueError("GESTURE action has no node")
        if gesture is None:
            raise ValueError("GESTURE requires gesture steps")
        commands, gesture_ms = plan_gesture(node.bounds, gesture)
        client.run_script(commands, timeout=gesture_ms / 1000 + len(commands) * 0.05 + 10)
    elif action.operation == "PRESS_ENTER":
        client.press_enter()
    elif action.operation == "BACK":
        client.back()
    elif action.operation == "HOME":
        client.home()
    elif action.operation == "RECENTS":
        client.press_keys("KEYCODE_APP_SWITCH", 1)
    elif action.operation == "ROTATE_PORTRAIT":
        client.rotate("portrait")
    elif action.operation == "ROTATE_LANDSCAPE":
        client.rotate("landscape")
    elif action.operation in {"WAIT", "DONE", "BLOCKED"}:
        pass
    else:
        raise ValueError(f"Unsupported action operation: {action.operation}")
    return toast


def _act(
    observation_id: str,
    action_id: str,
    text: str | None = None,
    scroll_direction: str = "up",
    wait_seconds: float | Literal["auto"] = 0.5,
    serial: str | None = None,
    drag_from: list[float] | None = None,
    drag_to: list[float] | None = None,
    drag_ms: int = DEFAULT_DRAG_MS,
    gesture: list[dict[str, Any]] | None = None,
    toast_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    if scroll_direction not in SCROLL_DIRECTIONS:
        raise ValueError("scroll_direction must be 'up', 'down', 'left', or 'right'")
    auto = wait_seconds == "auto"
    if not auto and not (isinstance(wait_seconds, int | float) and 0.0 <= wait_seconds <= 5.0):
        raise ValueError('wait_seconds must be between 0 and 5, or "auto"')
    for point in (drag_from, drag_to):
        if point is not None and (len(point) != 2 or not all(0.0 <= v <= 1.0 for v in point)):
            raise ValueError("drag_from and drag_to must be [x, y] fractions between 0 and 1")
    if not MIN_DRAG_MS <= drag_ms <= MAX_DRAG_MS:
        raise ValueError(f"drag_ms must be between {MIN_DRAG_MS} and {MAX_DRAG_MS}")

    client = _client(serial)
    cached = _cached(client, observation_id)
    action = _find_action(cached, action_id)
    node = _find_node(cached, action.node_id)

    if toast_timeout_seconds is not None:
        if not 0.0 < toast_timeout_seconds <= 5.0:
            raise ValueError("toast_timeout_seconds must be above 0 and at most 5")
        if action.operation not in {"TAP", "LONG_PRESS"}:
            raise ValueError("Toast capture is available for app taps and long presses only")

    session = _Session(client)
    if auto:
        session.begin()
    action_started = time.perf_counter()
    toast = _perform(
        client,
        cached,
        action,
        node,
        text,
        scroll_direction,
        drag_from,
        drag_to,
        drag_ms,
        gesture,
        toast_timeout_seconds,
    )

    action_ms = round((time.perf_counter() - action_started) * 1000)
    wait_started = time.perf_counter()
    if wait_seconds and not auto:
        time.sleep(float(wait_seconds))
    wait_ms = round((time.perf_counter() - wait_started) * 1000)
    capture_started = time.perf_counter()
    if action.operation in {"DONE", "BLOCKED"}:
        next_state = None
    elif auto:
        next_state = _settled_payload(session, cached)
    else:
        next_state = _next_observation(client)
    observation_timings = next_state.pop("_timings_ms", {}) if next_state else {}
    return {
        "status": "completed",
        "observation_id": observation_id,
        "action_id": action_id,
        "operation": action.operation,
        "next_observation": next_state,
        **({"toast": toast} if toast is not None else {}),
        "timings_ms": {
            "action_ms": action_ms,
            "wait_ms": wait_ms,
            **{f"post_action_{key}": value for key, value in observation_timings.items()},
            "post_action_capture_parse_ms": round((time.perf_counter() - capture_started) * 1000),
        },
    }


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_act(
    observation_id: str,
    action_id: str,
    text: str | None = None,
    scroll_direction: str = "up",
    wait_seconds: float | Literal["auto"] = 0.5,
    serial: str | None = None,
    detail: Detail = "compact",
    drag_from: list[float] | None = None,
    drag_to: list[float] | None = None,
    drag_ms: int = DEFAULT_DRAG_MS,
    gesture: list[dict[str, Any]] | None = None,
    toast_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Execute one bounded action from the latest exact UIAutomator observation.

    For a tap or long press in a configured app, set toast_timeout_seconds to
    watch for a toast from that app. This uses Android accessibility events.

    scroll_direction names the finger movement: "up" reveals content below, "left"
    reveals content to the right.

    wait_seconds is a fixed pause in seconds. "auto" instead polls the screen until
    it differs from the observation and then holds still (3 s at most).

    DRAG moves one finger from drag_from to drag_to over drag_ms milliseconds. Each
    point is [x, y] as fractions of the node bounds: [0, 0] is the top-left corner,
    [1, 1] the bottom-right. DRAG is offered on sliders and scrollable nodes.

    GESTURE runs a list of steps in one device shell, so the timing between steps
    holds. It is offered on sliders, scrollable nodes, and video surfaces. Points
    are fractions of the node bounds, as in DRAG. Steps:
    {"down": [x, y]}, {"move": [x, y], "ms": 300}, {"hold": ms}, {"up": true},
    {"tap": [x, y]}, and {"wheel": n, "at": [x, y]}, where n mouse-wheel notches
    scroll the content and a negative n reveals content below. A gesture has at
    most 50 steps and 10 seconds of moves and holds, and must end with the finger
    up. Each input call costs about 20 ms on an emulator, so a move takes about
    twice its ms. Example, wake a fast-scroll handle with one wheel notch, let the
    scroll settle, then drag the handle:
    [{"wheel": -1}, {"hold": 700}, {"down": [0.967, 0.21]}, {"hold": 150},
    {"move": [0.967, 0.95], "ms": 3000}, {"up": true}].
    """

    watch = _CrashWatch(_client(serial))
    try:
        result = _act(
            observation_id,
            action_id,
            text,
            scroll_direction,
            wait_seconds,
            serial,
            drag_from,
            drag_to,
            drag_ms,
            gesture,
            toast_timeout_seconds,
        )
    except (AdbError, ValueError) as exc:
        if watch.check():
            raise type(exc)(f"{exc}; the app crashed: {watch.summary()}") from exc
        raise
    result = result | {"next_observation": _shape(result["next_observation"], detail)}
    if watch.check():
        return result | {"status": "crashed", "crashes": watch.crashes}
    return result | {"crashes": []}


@mcp.tool(
    annotations=MUTATING,
    description=(
        "Press one allowlisted key on the screen of the latest observation. Keys: "
        + ", ".join(sorted(KEYS))
        + ". Use repeat with DEL to clear a field."
    ),
)
@_report_failures
def android_press_key(
    observation_id: str,
    key: str,
    repeat: int = 1,
    wait_seconds: float = 0.5,
    serial: str | None = None,
    detail: Detail = "compact",
) -> dict[str, Any]:
    if key not in KEYS:
        raise ValueError(f"key must be one of {', '.join(sorted(KEYS))}")
    if not 1 <= repeat <= MAX_KEY_REPEAT:
        raise ValueError(f"repeat must be between 1 and {MAX_KEY_REPEAT}")
    if not 0.0 <= wait_seconds <= 5.0:
        raise ValueError("wait_seconds must be between 0 and 5")
    client = _client(serial)
    _cached(client, observation_id)
    client.press_keys(f"KEYCODE_{key}", repeat)
    return {
        "status": "completed",
        "key": key,
        "repeat": repeat,
        "next_observation": _shape(_settle(client, wait_seconds), detail),
    }


def _start_uri(client: AdbClient, uri: str, package: str) -> str:
    if len(uri) > MAX_URI_CHARS or not URI_PATTERN.fullmatch(uri):
        raise ValueError("uri must be one absolute URI such as scheme://host/path")
    output = client.open_uri(uri, package)
    if "Error" in output:
        raise ValueError(output.strip())
    return output


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_open_uri(
    uri: str,
    package: str | None = None,
    wait_seconds: float = 1.0,
    serial: str | None = None,
    detail: Detail = "compact",
) -> dict[str, Any]:
    """Open a deep link with a VIEW intent that only a configured package can receive."""

    if not 0.0 <= wait_seconds <= 5.0:
        raise ValueError("wait_seconds must be between 0 and 5")
    package = _validate_package(package or _configured_package())
    client = _client(serial)
    output = _start_uri(client, uri, package)
    return {
        "status": "completed",
        "package": package,
        "output": output.strip(),
        "next_observation": _shape(_settle(client, wait_seconds), detail),
    }


def _poll(
    session: _Session,
    observation: Observation,
    wait: float,
    attempt: Callable[[Observation], Any],
) -> tuple[Observation, Any]:
    """Run `attempt` on the observation; while it reports a missing target, recapture.

    Only a StepError with `missing` set is retried, up to `wait` seconds. Any other
    failure, such as an ambiguous match, ends the step at once.
    """

    deadline = time.monotonic() + wait
    while True:
        try:
            return observation, attempt(observation)
        except steps_module.StepError as error:
            if not error.missing or time.monotonic() >= deadline:
                raise
        time.sleep(steps_module.SETTLE_POLL_SECONDS)
        observation = session.capture_checked()
        session.probe = None


def _wait_of(step: steps_module.Step) -> float:
    return steps_module.DEFAULT_WAIT_SECONDS if step.wait is None else step.wait


def _expect(
    session: _Session, step: steps_module.Step, observation: Observation
) -> Observation:
    sel = step.sel
    want = step.kind == "expect"

    def attempt(current: Observation) -> None:
        if steps_module.present(current, sel) == want:
            return
        verb = "is not on screen" if want else "is still on screen"
        raise steps_module.StepError(
            f"{sel.describe()} {verb} ({sel.match} match)",
            steps_module.hint(current, sel),
            missing=True,
        )

    return _poll(session, observation, step.wait or 0.0, attempt)[0]


def _do_step(
    session: _Session, step: steps_module.Step, observation: Observation
) -> tuple[Observation, str | None]:
    """Run one step against the current observation.

    Returns the observation to use next and, for a step that sent input, whether
    the screen "changed", stayed "unchanged", or kept moving ("unstable").
    """

    client = session.client
    kind = step.kind
    sel = step.sel
    if kind in {"expect", "expect_absent"}:
        return _expect(session, step, observation), None
    if kind == "screenshot":
        data = client.screenshot_png()
        session.note = screenshot_module.write_png(step.value, data)
        return observation, None
    if kind == "wait_for":
        session.probe = None
        deadline = time.monotonic() + step.timeout
        while True:
            try:
                observation = session.capture_checked()
                if steps_module.present(observation, sel):
                    return observation, None
            except BoundaryError:
                raise
            except AdbError:
                if time.monotonic() >= deadline:
                    raise
            if time.monotonic() >= deadline:
                raise steps_module.StepError(
                    f"{sel.describe()} did not appear ({step.match} match) "
                    f"within {step.timeout:g} s",
                    steps_module.hint(observation, sel),
                )
            time.sleep(steps_module.SETTLE_POLL_SECONDS)

    if kind == "scroll_until":
        return _scroll_until(session, step, observation)
    if kind in {"tap", "type"}:
        operation = "TYPE_TEXT" if kind == "type" else "LONG_PRESS" if step.long else "TAP"
        observation, (action, node) = _poll(
            session,
            observation,
            _wait_of(step),
            lambda current: steps_module.resolve_target(current, sel, operation, step.index),
        )
        session.begin()
        if kind == "tap":
            _perform(client, observation, action, node)
        else:
            _perform(client, observation, action, node, text=step.value)
            if step.submit:
                client.press_enter()
        return session.settle(observation, step.settle)
    session.begin()
    if kind == "back":
        _perform(client, observation, _required_action(observation, "BACK"), None)
        session.invalidate_pinned()
    elif kind == "key":
        if step.value == "ENTER":
            _perform(client, observation, _required_action(observation, "PRESS_ENTER"), None)
        else:
            client.press_keys(f"KEYCODE_{step.value}", 1)
    elif kind == "open_uri":
        _start_uri(client, step.value, _configured_package())
        session.invalidate_pinned()
    else:
        raise ValueError(f"Unsupported step: {kind}")
    return session.settle(observation, step.settle)


def _required_action(observation: Observation, operation: str) -> Action:
    action = steps_module.first_action(observation, operation)
    if action is None:
        raise steps_module.StepError(f"the observation offers no {operation} action")
    return action


def _scroll_until(
    session: _Session, step: steps_module.Step, observation: Observation
) -> tuple[Observation, str | None]:
    client = session.client
    sel = step.sel
    moved: str | None = None

    def give_up(current: Observation, reason: str) -> tuple[Observation, str | None]:
        """Wait out `wait` for the target before failing the step."""

        def attempt(latest: Observation) -> None:
            if not steps_module.present(latest, sel):
                raise steps_module.StepError(
                    f"{sel.describe()} ({sel.match} match) {reason}",
                    steps_module.hint(latest, sel),
                    missing=True,
                )

        waited, _ = _poll(session, current, _wait_of(step), attempt)
        return waited, moved

    if steps_module.present(observation, sel):
        return observation, None
    for swipes in range(step.max_swipes + 1):
        if steps_module.present(observation, sel):
            return observation, moved
        if swipes == step.max_swipes:
            break
        action = steps_module.first_action(observation, "SCROLL")
        node = next((n for n in observation.nodes if action and n.id == action.node_id), None)
        if action is None or node is None:
            return give_up(observation, "is not on screen and nothing on screen scrolls")
        _perform(client, observation, action, node, scroll_direction=step.direction)
        after = session.after_swipe()
        moved = "changed" if after.fingerprint != observation.fingerprint else "unchanged"
        if after.fingerprint == observation.fingerprint:
            return give_up(
                after, f"not found: the list stopped moving after {swipes + 1} swipes"
            )
        observation = after
    return give_up(observation, f"not found after {step.max_swipes} swipes")


ANIMATION_SETTINGS = (
    "window_animation_scale",
    "transition_animation_scale",
    "animator_duration_scale",
)


def _animations_off(client: AdbClient) -> dict[str, str]:
    """Set every animation scale to 0; return the previous values for restoring."""

    previous = {
        key: client.shell("settings", "get", "global", key).strip() for key in ANIMATION_SETTINGS
    }
    for key in ANIMATION_SETTINGS:
        client.shell("settings", "put", "global", key, "0")
    return previous


def _restore_animations(client: AdbClient, previous: dict[str, str]) -> None:
    for key, value in previous.items():
        try:
            if value in {"", "null"}:
                client.shell("settings", "delete", "global", key)
            else:
                client.shell("settings", "put", "global", key, value)
        except AdbError as exc:
            LOGGER.warning("Could not restore %s=%s: %s", key, value, exc)


def _run_steps(
    steps: list[dict[str, Any]],
    serial: str | None = None,
    detail: Detail = "compact",
    stop_on_failure: bool = True,
    animations: Literal["off"] | None = None,
) -> dict[str, Any]:
    parsed = steps_module.parse_steps(steps, KEYS)
    if animations not in {None, "off"}:
        raise ValueError('animations must be "off" or omitted')
    client = _client(serial)
    previous = _animations_off(client) if animations == "off" else None
    try:
        return _run_parsed(client, steps, parsed, detail, stop_on_failure)
    finally:
        if previous is not None:
            _restore_animations(client, previous)


def _run_parsed(
    client: AdbClient,
    steps: list[dict[str, Any]],
    parsed: list[steps_module.Step],
    detail: Detail,
    stop_on_failure: bool,
) -> dict[str, Any]:
    started = time.perf_counter()
    watch = _CrashWatch(client)
    session = _Session(client)
    observation = session.capture_checked()
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    halted = False
    checked_last = False
    for i, (raw, step) in enumerate(zip(steps, parsed, strict=True)):
        if halted:
            results.append({"i": i, "step": raw, "status": "skipped", "ms": 0})
            continue
        step_started = time.perf_counter()
        entry: dict[str, Any] = {"i": i, "step": raw}
        stop = False
        try:
            observation, ui = _do_step(session, step, observation)
            entry["status"] = "ok"
            if ui is not None:
                entry["ui"] = ui
            if session.note is not None:
                entry["screenshot"], session.note = session.note, None
        except steps_module.StepError as failure:
            entry["status"] = "failed"
            failures.append({"i": i, "reason": failure.reason, "candidates": failure.candidates})
            stop = stop_on_failure
        except BoundaryError as exc:
            entry["status"] = "failed"
            failures.append({"i": i, "reason": str(exc), "candidates": []})
            stop = True
        except (AdbError, ValueError) as exc:
            entry["status"] = "failed"
            failures.append({"i": i, "reason": str(exc), "candidates": []})
            stop = stop_on_failure
            session.probe = None
            try:
                observation = session.capture_checked()
            except AdbError:
                stop = True
        checked_last = False
        if entry["status"] == "failed" or (
            entry["status"] == "ok" and entry.get("ui") and watch.suspicious(observation)
        ):
            checked_last = True
            if watch.check():
                entry["status"] = "crashed"
                stop = True
        entry["ms"] = round((time.perf_counter() - step_started) * 1000)
        results.append(entry)
        halted = stop
    crashed = bool(watch.crashes)
    if not crashed and not checked_last:
        crashed = watch.check()
    status = "crashed" if crashed else "failed" if failures else "completed"
    return {
        "status": status,
        "crashes": watch.crashes,
        "steps": results,
        "failures": failures,
        "total_ms": round((time.perf_counter() - started) * 1000),
        "final_observation": _shape(_observation_payload(observation), detail),
    }


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_screenshot(path: str, serial: str | None = None) -> dict[str, Any]:
    """Save a PNG of the screen to a host path, for evidence. Returns no image data.

    The path must be absolute, end in .png, and sit under /tmp or the directory in
    JEV_SCREENSHOT_DIR. Only the path, size, and sha256 come back. The foreground
    app must be a configured one.
    """

    screenshot_module.check_path(path)
    client = _client(serial)
    _Session(client).capture_checked()
    return screenshot_module.write_png(path, client.screenshot_png())


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_steps(
    steps: list[dict[str, Any]],
    serial: str | None = None,
    detail: Detail = "compact",
    stop_on_failure: bool = True,
    animations: Literal["off"] | None = None,
) -> dict[str, Any]:
    """Run a known multi-step flow in one call. Each step finds its target by exact label.

    Steps (one kind per object):
    {"tap": "Label"} with optional "index" (0-based, in screen order) and "long": true;
    {"type": "text", "into": "Field label"};
    {"scroll_until": "Label", "direction": "up", "max_swipes": 10} ("up" reveals below;
    it first scrolls in one server call, then swipes);
    {"back": true}; {"key": "ENTER"} or any android_press_key key; every step that sends
    input takes "settle": seconds (default 3) as its wait limit for a screen change;
    {"expect": "Label"} and {"expect_absent": "Label"} check the screen only;
    tap, type (matches "into"), expect, expect_absent, wait_for and scroll_until take
    "match": "exact" (default), "prefix" (starts with, case-sensitive) or "regex"
    (re.fullmatch), for labels with live counts such as "Manga (13)";
    {"wait_for": "Label", "timeout": 5}; {"open_uri": "scheme://host/path"};
    {"screenshot": "/tmp/name.png"} (writes the file, returns path, size, sha256);
    {"type": "text", "into": "Field", "submit": true} presses Enter after typing.

    Selectors on tap, type (the "into" target), expect, expect_absent, wait_for and
    scroll_until: "id" (resource id, or the part after ":id/"), "class" (full or
    simple class name), and the booleans "checked", "enabled", "selected",
    "focused", "clickable". A step may use "id" or "class" with no label. With a
    label and a state, the target is a node in the label's row, so
    {"expect": "Incognito mode", "checked": false} reads that row's switch.
    tap, type and scroll_until wait up to "wait" seconds (default 2, 0 turns it off)
    for the target to appear; expect only waits when given "wait".

    Labels match the full text or content description in the chosen match mode,
    never a substring unless the mode is prefix or regex. No match,
    or several matches without "index", fails the step and lists the candidates.
    After each input the call waits until the screen changes and holds still, 3 s at
    most. animations="off" sets the system animation scales to 0 for the call and
    restores them afterwards. A package outside ANDROID_APP_PACKAGE always stops the
    run. Returns the per-step status and time, the failures, `crashes`, and the final
    observation, which android_act accepts. If a configured app crashed or hit an
    ANR during the run, `crashes` lists up to 3 {package, exception, first_frame}
    entries, the status is "crashed", and the run stops at the step where it showed.
    """

    return _run_steps(steps, serial, detail, stop_on_failure, animations)


@mcp.tool(annotations=READ_ONLY)
@_report_failures
def android_wait_for(
    text: str,
    absent: bool = False,
    timeout_seconds: float = 15.0,
    serial: str | None = None,
    detail: Detail = "compact",
) -> dict[str, Any]:
    """Poll the screen until text appears, or with absent=true until it is gone.

    Matching is a case-insensitive substring of node text or content description.
    A failed capture, common while an app starts, counts as a poll and is retried.
    The returned observation can be acted on.
    """

    needle = text.strip().casefold()
    if not needle:
        raise ValueError("text must not be empty")
    if not 0.0 < timeout_seconds <= MAX_WAIT_SECONDS:
        raise ValueError(f"timeout_seconds must be above 0 and at most {MAX_WAIT_SECONDS}")
    started = time.monotonic()
    polls = 0
    while True:
        polls += 1
        try:
            payload = _observe(serial)
        except AdbError:
            if time.monotonic() - started >= timeout_seconds:
                raise
            time.sleep(WAIT_POLL_SECONDS)
            continue
        payload.pop("_timings_ms", None)
        matched = _has_text(payload, needle) != absent
        waited = time.monotonic() - started
        if matched or waited >= timeout_seconds:
            return {
                "status": "matched" if matched else "timed_out",
                "polls": polls,
                "waited_ms": round(waited * 1000),
                "observation": _shape(payload, detail),
            }
        time.sleep(WAIT_POLL_SECONDS)


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_launch(package: str | None = None, serial: str | None = None) -> dict[str, str]:
    """Launch an app's launcher activity."""

    package = _validate_package(package or _configured_package())
    output = _client(serial).launch(package)
    return {"package": package, "output": output.strip()}


@mcp.tool(annotations=DESTRUCTIVE)
@_report_failures
def android_reset(
    package: str | None = None,
    serial: str | None = None,
    confirm: bool = False,
) -> dict[str, str]:
    """Clear one app's data and launch it; use only for an explicit test reset."""

    package = _validate_package(package or _configured_package())
    if not confirm:
        raise ValueError("android_reset requires confirm=true")
    client = _client(serial)
    cleared = client.clear_app_data(package)
    launched = client.launch(package)
    return {"package": package, "clear_output": cleared.strip(), "launch_output": launched.strip()}


@mcp.tool(annotations=READ_ONLY)
@_report_failures
def android_logcat(
    lines: int = 100,
    serial: str | None = None,
    package: str | None = None,
) -> dict[str, str | int]:
    """Return a bounded recent logcat tail for diagnostics."""

    bounded_lines = max(1, min(lines, 1000))
    package = _validate_package(package or _configured_package())
    return {
        "lines": bounded_lines,
        "package": package,
        "text": _client(serial).logcat(package, bounded_lines),
    }


@mcp.tool(annotations=MUTATING)
@_report_failures
def android_run(
    goal: str,
    serial: str | None = None,
    max_steps: int = 12,
    backend: Literal["auto", "typesafe", "openrouter"] = "auto",
    text_by_resource_id: dict[str, str] | None = None,
    wait_seconds: float = 0.5,
    detail: Detail = "compact",
) -> dict[str, Any]:
    """Run a bounded screenshot-free Jev loop against the configured Android app."""

    with httpx.Client(http2=True) as http_client:
        result = run_jev(
            goal,
            _observe,
            _act,
            serial=serial,
            max_steps=max_steps,
            backend=backend,
            http_client=http_client,
            completion_oracle=completion_oracle_for_goal(goal),
            text_by_resource_id=text_by_resource_id,
            wait_seconds=wait_seconds,
        )
    if "final_observation" in result:
        result["final_observation"] = _shape(result["final_observation"], detail)
    return result


def main() -> None:
    """Run the persistent local stdio server."""

    logging.basicConfig(level=logging.INFO)
    try:
        mcp.run()
    except AdbError:
        LOGGER.exception("Android operation failed")
        raise


if __name__ == "__main__":
    main()
