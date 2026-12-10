import hashlib
import json
from dataclasses import dataclass, field

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from jev_android_mcp import crash, screenshot, server, steps
from jev_android_mcp.adb import AdbError
from jev_android_mcp.models import Observation
from jev_android_mcp.state import parse_observation

PACKAGE = "com.example.reader"


@dataclass
class Item:
    label: str
    top: int
    kind: str = "button"
    goes_to: str | None = None


def _xml(items: list[Item], package: str = PACKAGE) -> str:
    nodes = []
    for item in items:
        clickable = "true" if item.kind in {"button", "edit"} else "false"
        cls = {
            "button": "android.widget.Button",
            "edit": "android.widget.EditText",
            "text": "android.widget.TextView",
            "scroll": "android.widget.ScrollView",
        }[item.kind]
        scrollable = "true" if item.kind == "scroll" else "false"
        bounds = f"[0,{item.top}][1000,{item.top + 90}]"
        nodes.append(
            f'<node text="{item.label}" class="{cls}" package="{package}" clickable="{clickable}"'
            f' enabled="true" focusable="true" scrollable="{scrollable}" bounds="{bounds}" />'
        )
    return (
        '<hierarchy rotation="0"><node class="android.widget.FrameLayout"'
        f' package="{package}" bounds="[0,0][1000,2000]" enabled="true">'
        + "".join(nodes)
        + "</node></hierarchy>"
    )


@dataclass
class ScriptedClient:
    """A device whose screens change when a labelled button is tapped."""

    screens: dict[str, list[Item]]
    current: str
    package: str = PACKAGE
    serial: str = "emulator-5554"
    calls: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
    captures: int = 0
    lag: int = 0
    foreign: set[str] = field(default_factory=set)
    _pending: list[str] = field(default_factory=list)

    fast: bool = False
    settings: dict[str, str] = field(
        default_factory=lambda: {
            "window_animation_scale": "1.0",
            "transition_animation_scale": "1.0",
            "animator_duration_scale": "null",
        }
    )
    dumpsys: int = 0
    probes: int = 0
    logcat_text: str = ""
    resumed: str = ""
    crash_reads: int = 0

    def activity_dump(self) -> str:
        self.dumpsys += 1
        return self.resumed

    def device_time(self) -> str:
        return "1000.000"

    def crash_log(self, since: str) -> str:
        self.crash_reads += 1
        assert since == "1000.000"
        return self.logcat_text

    def ui_probe(self) -> str | None:
        if not self.fast:
            return None
        self.probes += 1
        if self._pending and self.lag:
            self.lag -= 1
        elif self._pending:
            self.current = self._pending.pop(0)
        return self.current

    def shell(self, *args: str) -> str:
        self.calls.append(("shell", args))
        if args[:3] == ("settings", "get", "global"):
            return self.settings[args[3]] + "\n"
        if args[:3] == ("settings", "put", "global"):
            self.settings[args[3]] = args[4]
        if args[:3] == ("settings", "delete", "global"):
            self.settings[args[3]] = "null"
        return ""

    def ui_hierarchy_xml(self, timeout: float = 30.0, exclude=None) -> str:
        self.captures += 1
        if self._pending and self.lag:
            self.lag -= 1
        elif self._pending:
            self.current = self._pending.pop(0)
        package = "com.other.app" if self.current in self.foreign else self.package
        return _xml(self.screens[self.current], package)

    def _go(self, target: str | None) -> None:
        if target:
            self._pending.append(target)

    def tap(self, x: int, y: int) -> str:
        self.calls.append(("tap", (x, y)))
        for item in self.screens[self.current]:
            if item.top <= y < item.top + 90:
                self._go(item.goes_to)
        return ""

    def long_press(self, x: int, y: int) -> str:
        self.calls.append(("long_press", (x, y)))
        return ""

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> str:
        self.calls.append(("swipe", (x1, y1, x2, y2)))
        scroll = next((i for i in self.screens[self.current] if i.kind == "scroll"), None)
        if scroll is not None:
            self._go(scroll.goes_to)
        return ""

    def type_text(self, text: str) -> str:
        self.calls.append(("type_text", (text,)))
        return ""

    def back(self) -> str:
        self.calls.append(("back", ()))
        self._go("home")
        return ""

    def press_enter(self) -> str:
        self.calls.append(("press_enter", ()))
        return ""

    def press_keys(self, keycode: str, repeat: int) -> str:
        self.calls.append(("press_keys", (keycode, repeat)))
        return ""

    def open_uri(self, uri: str, package: str) -> str:
        self.calls.append(("open_uri", (uri, package)))
        self._go("home")
        return "Starting: Intent"


SCREENS = {
    "home": [
        Item("Library", 100, goes_to="home"),
        Item("More", 300, goes_to="more"),
        Item("Welcome", 500, kind="text"),
    ],
    "more": [
        Item("Settings", 100, goes_to="settings"),
        Item("Data", 300, goes_to="data"),
        Item("Data", 500, goes_to="data"),
    ],
    "settings": [Item("Search", 100, kind="edit"), Item("Back up", 300, goes_to="home")],
    "data": [Item("Create backup", 100, kind="text")],
    "list": [Item("Row 1", 100, kind="scroll", goes_to="list2")],
    "list2": [Item("Row 1", 100, kind="scroll", goes_to="list3"), Item("Row 2", 400, kind="text")],
    "list3": [Item("Row 1", 100, kind="scroll"), Item("Target", 400, kind="text")],
}


@pytest.fixture
def device(monkeypatch):
    monkeypatch.setenv("ANDROID_APP_PACKAGE", PACKAGE)
    monkeypatch.setattr(steps, "SETTLE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(steps, "SETTLE_POLL_SECONDS", 0.0)
    monkeypatch.setattr(steps, "DEFAULT_WAIT_SECONDS", 0.02)
    server._OBSERVATIONS.clear()
    client = ScriptedClient(SCREENS, "home")
    monkeypatch.setattr(server, "_client", lambda serial: client)
    return client


def _run(steps_: list[dict], **kwargs):
    return server._run_steps(steps_, **kwargs)


def _observation(screen: str) -> Observation:
    return parse_observation(_xml(SCREENS[screen]), "emulator-5554")


KEYS = {"SPACE", "TAB"}


def test_parse_accepts_each_kind() -> None:
    parsed = steps.parse_steps(
        [
            {"tap": "A", "index": 1, "long": True},
            {"type": "hi", "into": "Field"},
            {"scroll_until": "B", "direction": "down"},
            {"back": True},
            {"key": "ENTER"},
            {"key": "SPACE"},
            {"expect": "C"},
            {"expect_absent": "D"},
            {"wait_for": "E", "timeout": 2},
            {"open_uri": "app://x/y"},
        ],
        KEYS,
    )
    assert [s.kind for s in parsed][:3] == ["tap", "type", "scroll_until"]
    assert parsed[0].index == 1 and parsed[0].long
    assert parsed[2].direction == "down"
    assert parsed[8].timeout == 2.0


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ([], "non-empty"),
        ([{}], "exactly one"),
        ([{"tap": "A", "back": True}], "exactly one"),
        ([{"tap": "A", "into": "x"}], "does not take into"),
        ([{"tap": ""}], "non-empty string"),
        ([{"tap": "A", "index": -1}], "index"),
        ([{"type": "x"}], "into"),
        ([{"back": False}], "back"),
        ([{"key": "NOPE"}], "key must be"),
        ([{"scroll_until": "A", "direction": "sideways"}], "direction"),
        ([{"wait_for": "A", "timeout": 0}], "timeout"),
        (["tap"], "object"),
    ],
)
def test_parse_rejects_bad_steps_before_any_input(bad, message, device) -> None:
    with pytest.raises(ValueError, match=message):
        _run(bad)
    assert device.calls == []
    assert device.captures == 0


def test_flow_runs_in_one_call_and_waits_for_the_screen(device) -> None:
    device.lag = 2
    result = _run(
        [
            {"expect": "Welcome"},
            {"tap": "More"},
            {"expect": "Settings"},
            {"tap": "Settings"},
            {"expect": "Back up"},
            {"tap": "Back up"},
            {"expect": "Welcome"},
            {"expect_absent": "Settings"},
        ]
    )
    assert result["status"] == "completed", result["failures"]
    assert [s["status"] for s in result["steps"]] == ["ok"] * 8
    assert result["steps"][1]["ui"] == "changed"
    assert "ui" not in result["steps"][0]
    assert all({"i", "step", "status", "ms"} <= set(s) for s in result["steps"])
    assert "Welcome" in result["final_observation"]["screen_text"]
    assert "nodes" not in result["final_observation"]
    assert server._OBSERVATIONS["emulator-5554"].fingerprint


def test_missing_label_fails_with_near_matches_first(device) -> None:
    result = _run([{"tap": "More"}, {"tap": "settings"}, {"expect": "Settings"}])
    assert result["status"] == "failed"
    failure = result["failures"][0]
    assert failure["i"] == 1
    assert 'exact label "settings"' in failure["reason"]
    assert failure["candidates"][0] == "Settings"
    assert [s["status"] for s in result["steps"]] == ["ok", "failed", "skipped"]
    assert ("tap", (500, 345)) not in device.calls[1:]


def test_substring_never_matches(device) -> None:
    result = _run([{"tap": "Mor"}])
    assert result["status"] == "failed"
    assert device.calls == []


def test_ambiguous_label_lists_candidates_and_index_picks_one(device) -> None:
    device.current = "more"
    failed = _run([{"tap": "Data"}])
    failure = failed["failures"][0]
    assert "2 targets match" in failure["reason"]
    assert failure["candidates"][0].startswith("index 0: Data")
    assert failure["candidates"][1].startswith("index 1: Data")
    assert device.calls == []

    device.current = "more"
    picked = _run([{"tap": "Data", "index": 1}, {"expect": "Create backup"}])
    assert picked["status"] == "completed"
    assert device.calls == [("tap", (500, 545))]

    device.current = "more"
    out_of_range = _run([{"tap": "Data", "index": 5}])
    assert "out of range" in out_of_range["failures"][0]["reason"]


def test_stop_on_failure_false_runs_the_rest(device) -> None:
    result = _run([{"tap": "Nope"}, {"expect": "Welcome"}], stop_on_failure=False)
    assert [s["status"] for s in result["steps"]] == ["failed", "ok"]
    assert result["status"] == "failed"


def test_expect_and_expect_absent_only_check(device) -> None:
    result = _run([{"expect": "Nothing here"}], detail="full")
    failure = result["failures"][0]
    assert '"Nothing here" is not on screen' in failure["reason"]
    assert "Welcome" in failure["candidates"]
    assert "nodes" in result["final_observation"]

    result = _run([{"expect_absent": "Welcome"}])
    assert "still on screen" in result["failures"][0]["reason"]
    assert device.calls == []


def test_type_back_key_and_long_press(device) -> None:
    device.current = "settings"
    result = _run(
        [
            {"type": "hello", "into": "Search"},
            {"key": "ENTER"},
            {"key": "SPACE"},
            {"back": True},
            {"expect": "Welcome"},
        ]
    )
    assert result["status"] == "completed", result["failures"]
    assert [c[0] for c in device.calls] == ["type_text", "press_enter", "press_keys", "back"]
    assert device.calls[2] == ("press_keys", ("KEYCODE_SPACE", 1))


def test_long_tap_needs_a_long_clickable_target(device) -> None:
    result = _run([{"tap": "More", "long": True}])
    assert "LONG_PRESS" in result["failures"][0]["reason"]


def test_open_uri_uses_the_configured_package(device) -> None:
    device.current = "more"
    result = _run([{"open_uri": "app://home"}, {"expect": "Welcome"}])
    assert result["status"] == "completed"
    assert device.calls == [("open_uri", ("app://home", PACKAGE))]


def test_scroll_until_swipes_until_the_label_shows(device) -> None:
    device.current = "list"
    result = _run([{"scroll_until": "Target"}])
    assert result["status"] == "completed", result["failures"]
    assert [c[0] for c in device.calls] == ["swipe", "swipe"]


def test_scroll_until_stops_when_the_list_stops_moving(device) -> None:
    device.current = "list3"
    result = _run([{"scroll_until": "Missing"}])
    assert "stopped moving" in result["failures"][0]["reason"]
    assert len(device.calls) == 1


def test_scroll_until_is_bounded(device, monkeypatch) -> None:
    n = {"i": 0}

    def endless(timeout: float = 30.0, exclude=None) -> str:
        n["i"] += 1
        return _xml([Item(f"Row {n['i']}", 100, kind="scroll")])

    monkeypatch.setattr(device, "ui_hierarchy_xml", endless)
    result = _run([{"scroll_until": "Missing"}])
    assert "after 10 swipes" in result["failures"][0]["reason"]
    assert len(device.calls) == 10


def test_wait_for_times_out_with_a_reason(device) -> None:
    result = _run([{"wait_for": "Never", "timeout": 0.05}])
    assert "did not appear" in result["failures"][0]["reason"]


def test_wait_for_sees_a_late_label(device) -> None:
    device.lag = 1
    device._pending.append("more")
    result = _run([{"wait_for": "Settings", "timeout": 2}])
    assert result["status"] == "completed"


def test_foreign_package_stops_the_run_even_with_stop_on_failure_false(device) -> None:
    device.foreign = {"more"}
    result = _run(
        [{"tap": "More"}, {"tap": "Settings"}, {"expect": "x"}], stop_on_failure=False
    )
    assert result["status"] == "failed"
    assert "is not in ANDROID_APP_PACKAGE" in result["failures"][0]["reason"]
    assert [s["status"] for s in result["steps"]] == ["failed", "skipped", "skipped"]


def test_settle_waits_for_a_change_then_two_equal_captures() -> None:
    a, b, c = (_observation(n) for n in ("home", "more", "settings"))
    sequence = [a, a, b, c, c, c]
    taken: list[Observation] = []

    def capture() -> Observation:
        taken.append(sequence[len(taken)])
        return taken[-1]

    result, status = steps.settle(capture, lambda o: None, a.fingerprint, sleep=lambda s: None)
    assert (result.fingerprint, status) == (c.fingerprint, "changed")
    assert len(taken) == 5


def test_settle_reports_unchanged_after_the_timeout() -> None:
    a = _observation("home")
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += 1.0

    result, status = steps.settle(
        lambda: a, lambda o: None, a.fingerprint, timeout=3.0, sleep=sleep, clock=clock
    )
    assert status == "unchanged"
    assert result is a


def test_settle_reports_unstable_when_it_keeps_changing() -> None:
    views = [_observation(n) for n in ("home", "more", "settings")]
    count = [0]
    now = [0.0]

    def capture() -> Observation:
        count[0] += 1
        return views[count[0] % 3]

    def sleep(seconds: float) -> None:
        now[0] += 1.0

    base = _observation("data")
    _, status = steps.settle(
        capture, lambda o: None, base.fingerprint, timeout=5.0, sleep=sleep, clock=lambda: now[0]
    )
    assert status == "unstable"


def test_settle_retries_failed_captures_and_raises_the_last_if_none_work() -> None:
    a, b = _observation("home"), _observation("more")
    calls = [AdbError("busy"), b, b]

    def capture() -> Observation:
        item = calls.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    _, status = steps.settle(capture, lambda o: None, a.fingerprint, sleep=lambda s: None)
    assert status == "changed"

    now = [0.0]

    def always_fails() -> Observation:
        raise AdbError("down")

    def sleep(seconds: float) -> None:
        now[0] += 1.0

    with pytest.raises(AdbError, match="down"):
        steps.settle(always_fails, lambda o: None, a.fingerprint, sleep=sleep, clock=lambda: now[0])


def test_settle_lets_the_check_stop_the_poll() -> None:
    a = _observation("home")

    def check(observation: Observation) -> None:
        raise server.BoundaryError("outside")

    with pytest.raises(server.BoundaryError):
        steps.settle(lambda: a, check, a.fingerprint, sleep=lambda s: None)


def test_android_act_auto_waits_for_the_screen_to_change(device) -> None:
    server._observe()
    observation = server._OBSERVATIONS["emulator-5554"]
    action = next(a for a in observation.actions if a.label == "More")
    device.lag = 2
    result = server._act(observation.observation_id, action.id, wait_seconds="auto")
    assert "Settings" in [n["text"] for n in result["next_observation"]["nodes"]]


def test_android_act_rejects_other_wait_strings(device) -> None:
    server._observe()
    observation = server._OBSERVATIONS["emulator-5554"]
    with pytest.raises(ValueError, match="auto"):
        server._act(observation.observation_id, observation.actions[0].id, wait_seconds="soon")


ROW_XML = """<hierarchy rotation="0">
<node class="android.widget.FrameLayout" package="com.example.reader" enabled="true"
      bounds="[0,0][1000,2000]">
  <node class="android.view.View" package="com.example.reader" clickable="true" enabled="true"
        bounds="[0,100][1000,300]">
    <node text="Data and storage" class="android.widget.TextView" package="com.example.reader"
          enabled="true" bounds="[0,100][1000,180]" />
    <node text="Backups, space" class="android.widget.TextView" package="com.example.reader"
          enabled="true" bounds="[0,180][1000,300]" />
  </node>
  <node class="android.view.View" package="com.example.reader" clickable="true" enabled="true"
        bounds="[0,400][1000,600]">
    <node class="android.view.View" package="com.example.reader" clickable="true"
          enabled="true" bounds="[0,400][500,600]">
      <node text="Inner" class="android.widget.TextView" package="com.example.reader"
            enabled="true" bounds="[0,400][500,600]" />
    </node>
  </node>
</node></hierarchy>"""


def test_a_label_inside_a_clickable_row_taps_the_row() -> None:
    observation = parse_observation(ROW_XML, "emulator-5554")
    _, node = steps.resolve(observation, "Data and storage", "TAP")
    assert node.bounds.top == 100
    with pytest.raises(steps.StepError):
        steps.resolve(observation, "Data", "TAP")


def test_nested_clickables_resolve_to_the_innermost() -> None:
    observation = parse_observation(ROW_XML, "emulator-5554")
    _, node = steps.resolve(observation, "Inner", "TAP")
    assert node.bounds.right == 500


def _non_shell(device) -> list:
    return [c for c in device.calls if c[0] != "shell"]


def test_fast_settle_probes_then_takes_one_full_capture(device) -> None:
    device.fast = True
    device.lag = 1
    result = _run([{"tap": "More"}, {"expect": "Settings"}])
    assert result["status"] == "completed", result["failures"]
    assert result["steps"][0]["ui"] == "changed"
    assert device.captures == 2
    assert device.probes >= 3


def test_pinned_window_is_checked_once_per_run_and_after_back(device) -> None:
    device.fast = True
    _run([{"tap": "More"}, {"tap": "Settings"}, {"expect": "Back up"}])
    assert device.dumpsys == 1 + 1  # one pinned check, one crash check at the end
    device.dumpsys = 0
    device.current = "settings"
    _run([{"back": True}, {"tap": "More"}])
    assert device.dumpsys == 2 + 1


def test_max_swipes_overrides_the_bound(device) -> None:
    device.current = "list"
    result = _run([{"scroll_until": "Missing", "max_swipes": 1}])
    assert "after 1 swipes" in result["failures"][0]["reason"]
    with pytest.raises(ValueError, match="max_swipes"):
        _run([{"scroll_until": "x", "max_swipes": 0}])


def test_animations_off_sets_zero_and_restores_the_old_values(device) -> None:
    result = _run([{"tap": "More"}], animations="off")
    assert result["status"] == "completed"
    assert device.settings == {
        "window_animation_scale": "1.0",
        "transition_animation_scale": "1.0",
        "animator_duration_scale": "null",
    }
    puts = [c[1] for c in device.calls if c[0] == "shell" and c[1][1] == "put"]
    assert ("settings", "put", "global", "window_animation_scale", "0") in puts


def test_animations_are_restored_after_a_failure(device, monkeypatch) -> None:
    monkeypatch.setattr(server, "_do_step", lambda *a: (_ for _ in ()).throw(KeyError("boom")))
    with pytest.raises(KeyError):
        _run([{"tap": "More"}], animations="off")
    assert device.settings["window_animation_scale"] == "1.0"


def test_animations_are_left_alone_by_default(device) -> None:
    _run([{"tap": "More"}])
    assert all(c[0] != "shell" for c in device.calls)


def test_settle_fast_needs_a_change_that_repeats_once() -> None:
    seq = iter(["a", "b", "c", "c"])
    probe, status = steps.settle_fast(lambda: next(seq), "a")
    assert (probe, status) == ("c", "changed")


def test_settle_fast_reports_unchanged_and_unstable_after_the_timeout() -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 1.0
        return now[0]

    assert steps.settle_fast(lambda: "a", "a", timeout=3.0, clock=clock) == ("a", "unchanged")
    n = iter(range(100))
    _, status = steps.settle_fast(lambda: str(next(n)), "x", timeout=3.0, clock=clock)
    assert status == "unstable"


def test_settle_option_bounds_the_wait_for_an_unchanged_screen(device, monkeypatch) -> None:
    monkeypatch.setattr(steps, "SETTLE_TIMEOUT_SECONDS", 30.0)
    seen: list[float] = []
    real = steps.settle

    def spy(*args, timeout, **kwargs):
        seen.append(timeout)
        return real(*args, timeout=0.01, **kwargs)

    monkeypatch.setattr(steps, "settle", spy)
    result = _run([{"tap": "Library", "settle": 0.5}])
    assert result["steps"][0]["ui"] == "unchanged"
    assert seen == [0.5]
    with pytest.raises(ValueError, match="settle"):
        _run([{"tap": "Library", "settle": 0}])
    with pytest.raises(ValueError, match="does not take"):
        _run([{"expect": "x", "settle": 1}])


def test_scroll_until_waits_for_idle_once_per_swipe_and_captures_once(device) -> None:
    device.fast = True
    device.current = "list"
    result = _run([{"scroll_until": "Target"}])
    assert result["status"] == "completed", result["failures"]
    assert device.probes == 2
    assert device.captures == 3


CHIPS_XML = """<hierarchy rotation="0">
<node class="android.widget.FrameLayout" package="com.example.reader" enabled="true"
      bounds="[0,0][1000,2000]">
  <node text="All (16)" class="android.widget.Button" package="com.example.reader"
        clickable="true" enabled="true" bounds="[0,100][300,190]" />
  <node text="Manga (13)" class="android.widget.Button" package="com.example.reader"
        clickable="true" enabled="true" bounds="[0,200][300,290]" />
  <node text="Manga (14) extra" class="android.widget.Button" package="com.example.reader"
        clickable="true" enabled="true" bounds="[0,300][300,390]" />
  <node text="Anime (3)" class="android.widget.Button" package="com.example.reader"
        clickable="true" enabled="true" bounds="[0,400][300,490]" />
</node></hierarchy>"""


def _chips() -> Observation:
    return parse_observation(CHIPS_XML, "emulator-5554")


def test_exact_mode_rejects_a_count_the_label_lacks() -> None:
    with pytest.raises(steps.StepError, match=r"exact label \"Manga\""):
        steps.resolve(_chips(), "Manga", "TAP")
    assert not steps.is_visible(_chips(), "All")


def test_prefix_mode_matches_the_start_and_is_case_sensitive() -> None:
    _, node = steps.resolve(_chips(), "Anime", "TAP", match="prefix")
    assert node.bounds.top == 400
    assert steps.is_visible(_chips(), "All", "prefix")
    assert not steps.is_visible(_chips(), "anime", "prefix")
    assert not steps.is_visible(_chips(), "(16)", "prefix")


def test_prefix_mode_with_several_matches_needs_an_index_and_names_the_mode() -> None:
    with pytest.raises(steps.StepError, match=r"2 targets match \(prefix\)") as info:
        steps.resolve(_chips(), "Manga", "TAP", match="prefix")
    assert info.value.candidates[1].startswith("index 1: Manga (14) extra")
    _, node = steps.resolve(_chips(), "Manga", "TAP", index=1, match="prefix")
    assert node.bounds.top == 300


def test_regex_mode_uses_fullmatch() -> None:
    _, node = steps.resolve(_chips(), r"Manga \(\d+\)", "TAP", match="regex")
    assert node.bounds.top == 200
    assert steps.is_visible(_chips(), r"All \(\d+\)", "regex")
    assert not steps.is_visible(_chips(), r"All", "regex")
    assert not steps.is_visible(_chips(), r"\d+", "regex")
    with pytest.raises(steps.StepError, match="regex label"):
        steps.resolve(_chips(), r"Nope \(\d+\)", "TAP", match="regex")


def test_parse_accepts_match_modes_and_rejects_bad_ones() -> None:
    parsed = steps.parse_steps(
        [
            {"tap": "A", "match": "prefix"},
            {"type": "x", "into": "F.*", "match": "regex"},
            {"expect": "A", "match": "regex"},
            {"wait_for": "A", "match": "prefix"},
            {"scroll_until": "A", "match": "prefix"},
            {"expect_absent": "A", "match": "exact"},
        ],
        KEYS,
    )
    assert [s.match for s in parsed] == ["prefix", "regex", "regex", "prefix", "prefix", "exact"]
    for bad, message in [
        ({"tap": "A", "match": "fuzzy"}, "match must be"),
        ({"back": True, "match": "prefix"}, "match must be"),
        ({"tap": "(", "match": "regex"}, "invalid regex"),
    ]:
        with pytest.raises(ValueError, match=message):
            steps.parse_steps([bad], KEYS)


def test_match_modes_work_through_a_run_and_failures_name_the_mode(device) -> None:
    result = _run([{"tap": "Mo", "match": "prefix"}, {"expect": r"Set.*", "match": "regex"}])
    assert result["status"] == "completed", result["failures"]
    failed = _run([{"expect": "Zed", "match": "prefix"}])
    assert "(prefix match)" in failed["failures"][0]["reason"]
    device.current = "more"
    failed = _run([{"tap": "Dat", "match": "prefix"}])
    assert "2 targets match (prefix)" in failed["failures"][0]["reason"]


def test_settle_fast_ends_an_unchanged_screen_after_the_quiet_span() -> None:
    now = [0.0]
    probes = [0]

    def clock() -> float:
        return now[0]

    def probe() -> str:
        probes[0] += 1
        now[0] += 0.2
        return "a"

    assert steps.settle_fast(probe, "a", timeout=3.0, clock=clock) == ("a", "unchanged")
    assert now[0] < 1.5
    assert probes[0] >= 3


def test_settle_fast_still_sees_a_change_that_arrives_inside_the_quiet_span() -> None:
    now = [0.0]
    seq = iter(["a", "a", "b", "b"])

    def probe() -> str:
        now[0] += 0.2
        return next(seq)

    assert steps.settle_fast(probe, "a", clock=lambda: now[0]) == ("b", "changed")


def test_settle_fast_resets_the_quiet_span_when_the_screen_moves_and_returns() -> None:
    now = [0.0]
    seq = iter(["a", "a", "b", "a", "a", "a", "a"])

    def probe() -> str:
        now[0] += 0.2
        return next(seq)

    assert steps.settle_fast(probe, "a", clock=lambda: now[0]) == ("a", "unchanged")
    assert next(seq, None) is None


FATAL = """\
12-09 21:00:00.100  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main
12-09 21:00:00.100  4242  4242 E AndroidRuntime: Process: com.example.reader, PID: 4242
12-09 21:00:00.100  4242  4242 E AndroidRuntime: java.lang.IllegalStateException: boom
12-09 21:00:00.100  4242  4242 E AndroidRuntime: \tat com.example.Reader.open(Reader.kt:12)
12-09 21:00:00.100  4242  4242 E AndroidRuntime: \tat android.os.Handler.dispatch(Handler.java:1)
"""
OTHER_APP = FATAL.replace("com.example.reader", "com.other.app")
ANR = (
    "12-09 21:00:01.000   900   950 E ActivityManager: "
    "ANR in com.example.reader (com.example.reader/.Main)\n"
)
RESUMED_CRASH = (
    "  topResumedActivity=ActivityRecord{1 u0 "
    "com.example.reader/eu.kanade.tachiyomi.crash.CrashActivity t9}\n"
)


def test_parse_crashes_reads_a_fatal_exception_for_a_configured_package() -> None:
    found = crash.parse_crashes(FATAL, {PACKAGE})
    assert found == [
        {
            "package": PACKAGE,
            "exception": "java.lang.IllegalStateException: boom",
            "first_frame": "com.example.Reader.open(Reader.kt:12)",
        }
    ]


def test_parse_crashes_skips_other_packages_and_reads_anrs() -> None:
    assert crash.parse_crashes(OTHER_APP, {PACKAGE}) == []
    anr = crash.parse_crashes(OTHER_APP + ANR, {PACKAGE})
    assert [a["exception"] for a in anr] == ["ANR in com.example.reader (com.example.reader/.Main)"]


def test_parse_crashes_is_bounded_and_deduplicated() -> None:
    assert len(crash.parse_crashes(FATAL * 5, {PACKAGE})) == 1
    many = "".join(
        FATAL.replace("boom", f"boom{i}" + "x" * 900) for i in range(6)
    )
    found = crash.parse_crashes(many, {PACKAGE})
    assert len(found) == 3
    assert all(len(json.dumps(item)) <= 400 for item in found)


def test_crash_activity_entry_needs_the_app_and_the_crash_class() -> None:
    entry = crash.crash_activity_entry(RESUMED_CRASH, {PACKAGE})
    assert entry is not None and "CrashActivity" in entry["exception"]
    assert crash.crash_activity_entry(RESUMED_CRASH, {"com.other"}) is None
    main = RESUMED_CRASH.replace("crash.CrashActivity", "ui.main.MainActivity")
    assert crash.crash_activity_entry(main, {PACKAGE}) is None


def test_a_clean_run_reads_the_crash_log_once_and_reports_no_crashes(device) -> None:
    result = _run([{"tap": "More"}, {"expect": "Settings"}])
    assert result["status"] == "completed"
    assert result["crashes"] == []
    assert device.crash_reads == 1


def test_a_crash_after_the_last_step_marks_the_run_crashed(device) -> None:
    device.logcat_text = FATAL
    result = _run([{"tap": "More"}])
    assert result["status"] == "crashed"
    assert result["crashes"][0]["exception"].startswith("java.lang.IllegalState")


def test_a_failed_step_checks_the_log_and_stops_the_run_on_a_crash(device) -> None:
    device.logcat_text = FATAL
    result = _run([{"tap": "Nope"}, {"tap": "More"}, {"expect": "Settings"}], stop_on_failure=False)
    assert result["status"] == "crashed"
    assert [s["status"] for s in result["steps"]] == ["crashed", "skipped", "skipped"]
    assert device.crash_reads == 1


def test_a_failed_step_without_a_crash_stays_failed(device) -> None:
    result = _run([{"tap": "Nope"}])
    assert result["status"] == "failed"
    assert result["crashes"] == []
    assert device.crash_reads == 1


def test_the_crash_screen_stops_the_run_at_its_step(device) -> None:
    device.screens = {**SCREENS, "more": [Item("Whoops!", 100, kind="text")]}
    device.resumed = RESUMED_CRASH
    result = _run([{"tap": "More"}, {"expect": "Settings"}])
    assert [s["status"] for s in result["steps"]] == ["crashed", "skipped"]
    assert result["status"] == "crashed"
    assert "CrashActivity" in result["crashes"][0]["exception"]


def test_android_act_reports_a_crash(device) -> None:
    server._observe()
    observation = server._OBSERVATIONS["emulator-5554"]
    action = next(a for a in observation.actions if a.label == "More")
    device.logcat_text = FATAL
    result = server.android_act(observation.observation_id, action.id, wait_seconds=0)
    assert result["status"] == "crashed"
    assert result["crashes"][0]["package"] == PACKAGE
    device.logcat_text = ""
    server._observe()
    observation = server._OBSERVATIONS["emulator-5554"]
    ok = server.android_act(observation.observation_id, observation.actions[0].id, wait_seconds=0)
    assert ok["status"] == "completed" and ok["crashes"] == []


def _toggle_xml(incognito: bool, downloaded: bool) -> str:
    def row(top: int, title: str, rid: str, checked: bool) -> str:
        return (
            f'<node class="android.view.View" package="{PACKAGE}" clickable="true" enabled="true"'
            f' bounds="[0,{top}][1000,{top + 190}]">'
            f'<node text="{title}" class="android.widget.TextView" package="{PACKAGE}"'
            f' enabled="true" bounds="[0,{top}][700,{top + 190}]" />'
            f'<node class="android.widget.Switch" package="{PACKAGE}" resource-id="{rid}"'
            f' checkable="true" checked="{str(checked).lower()}" clickable="true" enabled="true"'
            f' bounds="[700,{top}][1000,{top + 190}]" />'
            "</node>"
        )

    return (
        f'<hierarchy rotation="0"><node class="android.widget.FrameLayout" package="{PACKAGE}"'
        ' enabled="true" bounds="[0,0][1000,2000]">'
        + row(100, "Incognito mode", "app:id/incognito_switch", incognito)
        + row(400, "Downloaded only", "app:id/downloaded_switch", downloaded)
        + f'<node text="Edit" class="android.widget.EditText" package="{PACKAGE}"'
        ' clickable="true" enabled="false" focused="true" bounds="[0,700][1000,800]" />'
        "</node></hierarchy>"
    )


def _toggles(incognito: bool = False, downloaded: bool = True) -> Observation:
    return parse_observation(_toggle_xml(incognito, downloaded), "emulator-5554")


def test_state_selector_reads_the_switch_in_the_labels_row() -> None:
    sel = steps.Sel("Incognito mode", flags=(("checked", False),))
    assert steps.present(_toggles(incognito=False), sel)
    assert not steps.present(_toggles(incognito=True), sel)
    other = steps.Sel("Downloaded only", flags=(("checked", True),))
    assert steps.present(_toggles(), other)
    assert not steps.present(_toggles(), steps.Sel("Downloaded only", flags=(("checked", False),)))


def test_state_selector_taps_the_switch_not_the_row() -> None:
    sel = steps.Sel("Incognito mode", flags=(("checked", False),))
    _, node = steps.resolve_target(_toggles(), sel, "TAP")
    assert node.class_name.endswith("Switch")


def test_a_failed_state_selector_shows_the_actual_state() -> None:
    sel = steps.Sel("Incognito mode", flags=(("checked", True),))
    with pytest.raises(steps.StepError, match="checked=true") as info:
        steps.resolve_target(_toggles(incognito=False), sel, "TAP")
    assert info.value.missing
    assert any("Switch" in c and "checked=false" in c for c in info.value.candidates)


def test_id_matches_exact_or_after_the_id_prefix() -> None:
    for wanted in ("incognito_switch", "app:id/incognito_switch"):
        nodes = steps.find_nodes(_toggles(), steps.Sel(id=wanted))
        assert [n.resource_id for n in nodes] == ["app:id/incognito_switch"]
    assert steps.find_nodes(_toggles(), steps.Sel(id="switch")) == []


def test_class_matches_full_or_simple_name_and_needs_an_index_when_ambiguous() -> None:
    assert len(steps.find_nodes(_toggles(), steps.Sel(cls="Switch"))) == 2
    assert len(steps.find_nodes(_toggles(), steps.Sel(cls="android.widget.Switch"))) == 2
    with pytest.raises(steps.StepError, match="2 nodes match") as info:
        steps.resolve_target(_toggles(), steps.Sel(cls="Switch"), "TAP")
    assert info.value.candidates[0].startswith("index 0: Switch id=incognito_switch")
    _, node = steps.resolve_target(_toggles(), steps.Sel(cls="Switch"), "TAP", index=1)
    assert node.resource_id == "app:id/downloaded_switch"


def test_other_state_flags_filter_nodes() -> None:
    edit = steps.Sel(cls="EditText")
    assert steps.present(_toggles(), steps.Sel(cls="EditText", flags=(("focused", True),)))
    assert not steps.present(_toggles(), steps.Sel(cls="EditText", flags=(("enabled", True),)))
    assert steps.present(_toggles(), steps.Sel(cls="EditText", flags=(("enabled", False),)))
    assert steps.present(_toggles(), steps.Sel(id="incognito_switch", flags=(("clickable", True),)))
    assert edit.plain is False


def test_parse_selectors_and_waits() -> None:
    parsed = steps.parse_steps(
        [
            {"tap": None, "id": "ok_button"},
            {"expect": "Incognito mode", "checked": False, "wait": 1.5},
            {"expect_absent": "", "class": "ProgressBar"},
            {"type": "hi", "into": "", "id": "search_field", "submit": True},
            {"scroll_until": "X", "enabled": True, "wait": 0},
        ],
        KEYS,
    )
    assert parsed[0].sel == steps.Sel(None, "exact", "ok_button", None, ())
    assert parsed[1].sel.flags == (("checked", False),) and parsed[1].wait == 1.5
    assert parsed[2].cls == "ProgressBar" and parsed[2].sel.label is None
    assert parsed[3].submit and parsed[3].sel.id == "search_field"
    assert parsed[4].wait == 0.0
    for bad, message in [
        ({"tap": ""}, "non-empty"),
        ({"tap": "A", "checked": "yes"}, "checked must be"),
        ({"tap": "A", "id": ""}, "id needs"),
        ({"back": True, "id": "x"}, "does not take"),
        ({"tap": "A", "wait": -1}, "wait must be"),
        ({"wait_for": "A", "wait": 1}, "does not take"),
        ({"type": "x", "into": "F", "submit": 1}, "submit"),
    ]:
        with pytest.raises(ValueError, match=message):
            steps.parse_steps([bad], KEYS)


def test_selectors_work_through_a_run(device) -> None:
    device.screens = {**SCREENS, "toggles": []}
    device.current = "home"
    original = device.ui_hierarchy_xml
    device.ui_hierarchy_xml = lambda timeout=30.0, exclude=None: _toggle_xml(False, True)
    result = _run(
        [
            {"expect": "Incognito mode", "checked": False},
            {"expect": "Downloaded only", "checked": True},
            {"expect_absent": "Incognito mode", "checked": True},
            {"expect": "", "id": "downloaded_switch"},
        ]
    )
    assert result["status"] == "completed", result["failures"]
    failed = _run([{"expect": "Incognito mode", "checked": True}])
    assert "checked=true" in failed["failures"][0]["reason"]
    assert any("checked=false" in c for c in failed["failures"][0]["candidates"])
    tapped = _run([{"tap": "Incognito mode", "checked": False}])
    assert tapped["status"] == "completed", tapped["failures"]
    assert ("tap", (850, 195)) in device.calls
    del original


def _appearing(device, lag: int) -> None:
    device.lag = lag
    device._pending.append("more")


def test_tap_waits_for_a_target_that_appears_late(device) -> None:
    _appearing(device, 3)
    result = _run([{"tap": "Settings", "wait": 5}])
    assert result["status"] == "completed", result["failures"]
    assert device.captures > 2


def test_wait_zero_fails_at_once_and_default_wait_is_applied(device, monkeypatch) -> None:
    _appearing(device, 3)
    fast = _run([{"tap": "Settings", "wait": 0}])
    assert fast["status"] == "failed"
    assert device.captures == 1

    monkeypatch.setattr(steps, "DEFAULT_WAIT_SECONDS", 5.0)
    device.current = "home"
    device.captures = 0
    _appearing(device, 3)
    late = _run([{"tap": "Settings"}])
    assert late["status"] == "completed", late["failures"]


def test_an_ambiguous_target_does_not_wait(device, monkeypatch) -> None:
    monkeypatch.setattr(steps, "DEFAULT_WAIT_SECONDS", 30.0)
    device.current = "more"
    result = _run([{"tap": "Data"}])
    assert "2 targets match" in result["failures"][0]["reason"]
    assert device.captures == 1


def test_type_waits_for_its_field(device) -> None:
    device.current = "home"
    device._pending.append("settings")
    device.lag = 3
    result = _run([{"type": "hi", "into": "Search", "wait": 5}])
    assert result["status"] == "completed", result["failures"]
    assert ("type_text", ("hi",)) in device.calls


def test_expect_is_immediate_unless_wait_is_given(device) -> None:
    _appearing(device, 3)
    assert _run([{"expect": "Settings"}])["status"] == "failed"
    device.current = "home"
    _appearing(device, 3)
    waited = _run([{"expect": "Settings", "wait": 5}])
    assert waited["status"] == "completed", waited["failures"]
    device.current = "more"
    gone = _run([{"expect_absent": "Settings", "wait": 0.05}])
    assert gone["status"] == "failed"


def test_scroll_until_waits_before_it_gives_up(device) -> None:
    device.current = "list3"
    device.screens = {**SCREENS, "late": [Item("Row 1", 100, kind="scroll"), Item("Late", 400)]}
    device._pending.append("late")
    device.lag = 3
    result = _run([{"scroll_until": "Late", "wait": 5}])
    assert result["status"] == "completed", result["failures"]
    device.current = "list3"
    none = _run([{"scroll_until": "Never", "wait": 0}])
    assert none["status"] == "failed"


def test_submit_presses_enter_after_typing(device) -> None:
    device.current = "settings"
    result = _run([{"type": "Local", "into": "Search", "submit": True}])
    assert result["status"] == "completed", result["failures"]
    names = [c[0] for c in device.calls]
    assert names == ["type_text", "press_enter"]
    device.calls.clear()
    _run([{"type": "Local", "into": "Search"}])
    assert [c[0] for c in device.calls] == ["type_text"]


PNG = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\rIHDR"
    + (1080).to_bytes(4, "big")
    + (2400).to_bytes(4, "big")
)


@pytest.fixture
def shots(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_SCREENSHOT_DIR", str(tmp_path))
    return tmp_path


def test_screenshot_paths_are_limited_to_tmp_and_the_configured_directory(shots, tmp_path) -> None:
    assert screenshot.check_path("/tmp/jev-a.png").name == "jev-a.png"
    assert screenshot.check_path(str(tmp_path / "a" / "b.png")).name == "b.png"
    for bad in [
        "/etc/passwd.png",
        "/tmp/../etc/x.png",
        "relative.png",
        "/tmp/shot.txt",
        "/var/tmp/x.png",
        "",
    ]:
        with pytest.raises(ValueError):
            screenshot.check_path(bad)
    link = tmp_path / "link.png"
    link.symlink_to("/etc/hosts")
    with pytest.raises(ValueError, match="symbolic"):
        screenshot.check_path(str(link))


def test_screenshots_outside_tmp_are_rejected_without_the_env(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("JEV_SCREENSHOT_DIR", raising=False)
    with pytest.raises(ValueError, match="under /tmp"):
        screenshot.check_path(str(tmp_path / "a.png"))


def test_write_png_returns_metadata_only_and_refuses_other_data(shots) -> None:
    out = screenshot.write_png(str(shots / "s.png"), PNG)
    assert out["bytes"] == len(PNG) and (out["width"], out["height"]) == (1080, 2400)
    assert out["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert (shots / "s.png").read_bytes() == PNG
    assert set(out) == {"path", "bytes", "width", "height", "sha256"}
    with pytest.raises(ValueError, match="PNG"):
        screenshot.write_png(str(shots / "t.png"), b"not an image at all, sorry")
    assert not (shots / "t.png").exists()


def test_android_screenshot_tool_and_step(device, shots) -> None:
    device.screenshot_png = lambda: PNG
    tool = server.android_screenshot(str(shots / "tool.png"))
    assert tool["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert (shots / "tool.png").exists()
    with pytest.raises(ToolError):
        _call_screenshot("/etc/evil.png")
    result = _run([{"screenshot": str(shots / "step.png")}, {"expect": "Welcome"}])
    assert result["status"] == "completed", result["failures"]
    assert result["steps"][0]["screenshot"]["bytes"] == len(PNG)
    assert "ui" not in result["steps"][0]
    with pytest.raises(ValueError, match="under /tmp"):
        _run([{"screenshot": "/etc/evil.png"}])


def _call_screenshot(path: str):
    try:
        return server.android_screenshot(path)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
