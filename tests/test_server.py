import asyncio
from dataclasses import dataclass, field

import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from test_state import LONG_CLICKABLE_XML, PINNED_DUMPSYS, XML

from jev_android_mcp import server
from jev_android_mcp.adb import AdbError, Device
from jev_android_mcp.models import Bounds
from jev_android_mcp.state import parse_observation


@dataclass
class FakeClient:
    serial: str = "emulator-5554"
    calls: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
    activities: str = ""
    screens: list[str | Exception] = field(default_factory=list)
    start_output: str = "Starting: Intent { act=android.intent.action.VIEW }"
    excluded: Bounds | None = None

    def activity_dump(self) -> str:
        return self.activities

    def device_time(self) -> str:
        return "1000.000"

    def crash_log(self, since: str) -> str:
        return ""

    def ui_hierarchy_xml(self, timeout: float = 30.0, exclude: Bounds | None = None) -> str:
        self.excluded = exclude
        screen = self.screens.pop(0) if len(self.screens) > 1 else (self.screens or [XML])[0]
        if isinstance(screen, Exception):
            raise screen
        return screen

    def press_keys(self, keycode: str, repeat: int) -> str:
        self.calls.append(("press_keys", (keycode, repeat)))
        return ""

    def open_uri(self, uri: str, package: str) -> str:
        self.calls.append(("open_uri", (uri, package)))
        return self.start_output

    def tap(self, x: int, y: int) -> str:
        self.calls.append(("tap", (x, y)))
        return ""

    def long_press(self, x: int, y: int) -> str:
        self.calls.append(("long_press", (x, y)))
        return ""

    def type_text(self, text: str) -> str:
        self.calls.append(("type_text", (text,)))
        return ""

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> str:
        self.calls.append(("swipe", (x1, y1, x2, y2, duration_ms)))
        return ""

    def run_script(self, commands: list[list[str]], timeout: float) -> str:
        self.calls.append(("run_script", (commands,)))
        return ""

    def press_enter(self) -> str:
        self.calls.append(("press_enter", ()))
        return ""

    def back(self) -> str:
        self.calls.append(("back", ()))
        return ""

    def home(self) -> str:
        self.calls.append(("home", ()))
        return ""

    def rotate(self, orientation: str) -> str:
        self.calls.append(("rotate", (orientation,)))
        return ""


def _prepare(monkeypatch) -> tuple[FakeClient, dict]:
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.reader")
    observation = parse_observation(XML, "emulator-5554")
    client = FakeClient()
    server._OBSERVATIONS.clear()
    server._remember(observation)
    monkeypatch.setattr(server, "_client", lambda serial: client)
    return client, observation.model_dump(mode="json")


def test_configured_package_is_required_and_validated(monkeypatch) -> None:
    monkeypatch.delenv("ANDROID_APP_PACKAGE", raising=False)
    with pytest.raises(ValueError, match="ANDROID_APP_PACKAGE"):
        server._configured_package()

    monkeypatch.setenv("ANDROID_APP_PACKAGE", "not a package")
    with pytest.raises(ValueError, match="ANDROID_APP_PACKAGE"):
        server._configured_package()

    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.reader")
    assert server._configured_package() == "com.example.reader"


def _action(observation: dict, operation: str) -> dict:
    return next(action for action in observation["actions"] if action["operation"] == operation)


@pytest.mark.parametrize(
    ("operation", "text", "scroll_direction", "expected_call"),
    [
        ("TAP", None, "up", "tap"),
        ("TYPE_TEXT", "hello", "up", "type_text"),
        ("SCROLL", None, "down", "swipe"),
        ("PRESS_ENTER", None, "up", "press_enter"),
        ("BACK", None, "up", "back"),
        ("HOME", None, "up", "home"),
        ("ROTATE_PORTRAIT", None, "up", "rotate"),
        ("ROTATE_LANDSCAPE", None, "up", "rotate"),
        ("WAIT", None, "up", None),
        ("DONE", None, "up", None),
        ("BLOCKED", None, "up", None),
    ],
)
def test_android_act_executes_each_bounded_operation(
    monkeypatch,
    operation: str,
    text: str | None,
    scroll_direction: str,
    expected_call: str | None,
) -> None:
    client, observation = _prepare(monkeypatch)
    action = _action(observation, operation)

    result = server.android_act(
        observation_id=observation["observation_id"],
        action_id=action["id"],
        text=text,
        scroll_direction=scroll_direction,
        wait_seconds=0,
        serial="emulator-5554",
    )

    assert result["operation"] == operation
    assert [call[0] for call in client.calls] == ([] if expected_call is None else [expected_call])


def test_android_act_captures_toast_for_one_configured_app_tap(monkeypatch) -> None:
    client, observation = _prepare(monkeypatch)
    action = _action(observation, "TAP")

    def capture(device, package, act, timeout):
        assert device is client
        assert package == "com.example.reader"
        assert timeout == 3
        assert client.calls == []
        act()
        return {"status": "observed", "text": "Try again"}

    monkeypatch.setattr(server, "capture_toast", capture)
    result = server.android_act(
        observation_id=observation["observation_id"],
        action_id=action["id"],
        toast_timeout_seconds=3,
        wait_seconds=0,
    )

    assert result["toast"] == {"status": "observed", "text": "Try again"}
    assert result["next_observation"] is not None
    assert [call[0] for call in client.calls] == ["tap"]


def test_device_list_preserves_adb_device_state(monkeypatch) -> None:
    monkeypatch.setattr(
        server.AdbClient,
        "list_devices",
        staticmethod(lambda: [Device("emulator-5554", "device", "model:test")]),
    )

    assert server.device_list() == [
        {"serial": "emulator-5554", "state": "device", "details": "model:test"}
    ]


def _call_tool(name: str, arguments: dict) -> object:
    return asyncio.run(server.mcp.call_tool(name, arguments))


def test_package_env_accepts_a_comma_separated_list(monkeypatch) -> None:
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.reader, com.example.reader.dev")

    assert server._configured_package() == "com.example.reader"
    assert server._allowed_packages() == {"com.example.reader", "com.example.reader.dev"}
    assert server._validate_package("com.example.reader.dev") == "com.example.reader.dev"


def test_package_env_rejects_an_invalid_list_entry(monkeypatch) -> None:
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.reader,not a package")
    with pytest.raises(ValueError, match="not a package"):
        server._allowed_packages()


def test_observe_accepts_any_listed_package(monkeypatch) -> None:
    _prepare(monkeypatch)
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.other,com.example.reader")

    assert server.android_observe(serial="emulator-5554")["package"] == "com.example.reader"


@pytest.mark.parametrize(
    "installer", ["com.google.android.packageinstaller", "com.android.packageinstaller"]
)
def test_observe_accepts_the_system_package_installer(monkeypatch, installer) -> None:
    client, _ = _prepare(monkeypatch)
    client.screens = [XML.replace('package="com.example.reader"', f'package="{installer}"')]

    assert server.android_observe(serial="emulator-5554")["package"] == installer


def test_reset_refuses_the_system_package_installer(monkeypatch) -> None:
    _prepare(monkeypatch)

    with pytest.raises(ToolError, match="not in ANDROID_APP_PACKAGE"):
        _call_tool(
            "android_reset",
            {"package": "com.google.android.packageinstaller", "confirm": True},
        )


def test_observe_error_names_foreground_and_allowed_packages(monkeypatch) -> None:
    _prepare(monkeypatch)
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.release,com.example.dev")

    with pytest.raises(ToolError) as caught:
        _call_tool("android_observe", {"serial": "emulator-5554"})

    assert not isinstance(caught.value, UnexpectedToolError)
    message = str(caught.value)
    assert "com.example.reader" in message
    assert "com.example.release, com.example.dev" in message


def test_adb_failure_text_reaches_the_client(monkeypatch) -> None:
    _prepare(monkeypatch)

    def offline(serial):
        raise AdbError("device emulator-5554 is offline")

    monkeypatch.setattr(server, "_client", offline)

    with pytest.raises(ToolError, match="device emulator-5554 is offline") as caught:
        _call_tool("android_observe", {"serial": "emulator-5554"})
    assert not isinstance(caught.value, UnexpectedToolError)


def test_logcat_accepts_a_listed_package(monkeypatch) -> None:
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.example.reader,com.example.reader.dev")

    class LogClient:
        def logcat(self, package: str, lines: int) -> str:
            return f"{package}:{lines}"

    monkeypatch.setattr(server, "_client", lambda serial: LogClient())

    result = server.android_logcat(lines=5, package="com.example.reader.dev")
    assert result["text"] == "com.example.reader.dev:5"


def _pip_taps(payload: dict) -> list[dict]:
    return [
        action
        for action in payload["actions"]
        if action["operation"] == "TAP" and "Picture-in-picture window" in action["label"]
    ]


def test_observe_offers_a_tap_on_an_allowed_pinned_window(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    client.activities = PINNED_DUMPSYS

    assert len(_pip_taps(server.android_observe())) == 1


def test_observe_ignores_a_pinned_window_of_another_package(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    client.activities = PINNED_DUMPSYS.replace("com.example.reader", "com.example.other")

    assert _pip_taps(server.android_observe()) == []


def test_observe_keeps_the_allowed_pinned_window_out_of_the_capture(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    client.activities = PINNED_DUMPSYS

    server.android_observe()

    assert client.excluded == PINNED[1]


def test_observe_captures_everything_without_an_allowed_pinned_window(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    client.activities = PINNED_DUMPSYS.replace("com.example.reader", "com.example.other")

    server.android_observe()

    assert client.excluded is None


def test_observe_survives_a_failed_activity_dump(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)

    def broken() -> str:
        raise AdbError("dumpsys failed")

    monkeypatch.setattr(client, "activity_dump", broken)

    assert _pip_taps(server.android_observe()) == []


PINNED = ("com.example.reader", Bounds(left=440, top=1959, right=1038, bottom=2295))
PINNED_CENTER = (739, 2127)


def _expand_pip(monkeypatch, activities: str) -> FakeClient:
    client, _ = _prepare(monkeypatch)
    client.activities = activities
    observation = server._remember(parse_observation(XML, "emulator-5554", pinned=PINNED))
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    action = next(action for action in observation.actions if action.operation == "EXPAND_PIP")

    server.android_act(
        observation_id=observation.observation_id,
        action_id=action.id,
        wait_seconds=0,
        serial="emulator-5554",
    )
    return client


def test_expand_pip_taps_the_menu_center_while_the_window_stays_pinned(monkeypatch) -> None:
    client = _expand_pip(monkeypatch, PINNED_DUMPSYS)

    assert client.calls == [("tap", PINNED_CENTER), ("tap", PINNED_CENTER)]


def test_expand_pip_stops_after_one_tap_when_the_window_is_no_longer_pinned(monkeypatch) -> None:
    client = _expand_pip(monkeypatch, "")

    assert client.calls == [("tap", PINNED_CENTER)]


def test_long_press_holds_the_node_center(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    observation = parse_observation(LONG_CLICKABLE_XML, "emulator-5554")
    server._remember(observation)
    action = next(action for action in observation.actions if action.operation == "LONG_PRESS")

    result = server.android_act(
        observation_id=observation.observation_id,
        action_id=action.id,
        wait_seconds=0,
        serial="emulator-5554",
    )

    assert result["operation"] == "LONG_PRESS"
    assert client.calls == [("long_press", (155, 55))]


RECENTS_XML = """<hierarchy rotation="0">
<node package="com.google.android.apps.nexuslauncher"
 resource-id="com.google.android.apps.nexuslauncher:id/overview_panel"
 bounds="[0,0][1080,2400]">
 <node package="com.google.android.apps.nexuslauncher"
  resource-id="com.google.android.apps.nexuslauncher:id/task_view_single"
  clickable="true" bounds="[173,207][907,2006]">
  <node package="com.google.android.apps.nexuslauncher" content-desc="Reader"
   resource-id="com.google.android.apps.nexuslauncher:id/snapshot" bounds="[173,375][907,2006]" />
 </node>
</node>
</hierarchy>"""


def test_open_recents_and_swipe_observed_task_card(monkeypatch) -> None:
    client, initial = _prepare(monkeypatch)
    client.screens = [RECENTS_XML]
    result = server.android_act(initial["observation_id"], _action(initial, "RECENTS")["id"])
    recents = result["next_observation"]
    swipe = _action(recents, "SWIPE_AWAY_TASK")
    assert swipe["label"] == "Swipe away Reader"
    server.android_act(recents["observation_id"], swipe["id"], wait_seconds=0)
    assert client.calls == [
        ("press_keys", ("KEYCODE_APP_SWITCH", 1)),
        ("swipe", (540, 1106, 540, 5, 300)),
    ]


def test_swipe_away_rejects_a_card_that_moved(monkeypatch) -> None:
    client, _ = _prepare(monkeypatch)
    client.screens = [RECENTS_XML, RECENTS_XML.replace("[173,207]", "[215,207]")]
    recents = server.android_observe()
    swipe = _action(recents, "SWIPE_AWAY_TASK")

    with pytest.raises(ToolError, match="Recents card changed"):
        server.android_act(recents["observation_id"], swipe["id"], wait_seconds=0)
    assert client.calls == []


@pytest.mark.parametrize("still_pinned", [True, False])
def test_dismiss_pip_uses_top_end_control_only_while_target_is_pinned(
    monkeypatch, still_pinned
) -> None:
    client, _ = _prepare(monkeypatch)
    client.activities = PINNED_DUMPSYS
    monkeypatch.setattr(client, "display_density", lambda: 420, raising=False)
    observation = server.android_observe()

    def open_menu(seconds: float) -> None:
        if not still_pinned:
            client.activities = ""

    monkeypatch.setattr(server.time, "sleep", open_menu)
    server.android_act(
        observation["observation_id"], _action(observation, "DISMISS_PIP")["id"], wait_seconds=0
    )
    expected = [("tap", PINNED_CENTER)]
    if still_pinned:
        expected.append(("tap", (975, 2022)))
    assert client.calls == expected
