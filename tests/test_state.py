from jev_android_mcp.models import Bounds
from jev_android_mcp.state import merge_windows, parse_observation, pinned_window

XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout"
        package="com.example.reader" clickable="false" enabled="true"
        focusable="false" focused="false" scrollable="false"
        checkable="false" checked="false" selected="false" password="false"
        bounds="[0,0][1080,1920]">
    <node index="0" text="Search" resource-id="app:id/search" class="android.widget.Button"
          package="com.example.reader" clickable="true" enabled="true"
          focusable="true" focused="false" scrollable="false"
          checkable="false" checked="false" selected="false" password="false"
          bounds="[10,10][300,100]" />
    <node index="1" text="" resource-id="" class="android.widget.EditText"
          package="com.example.reader" clickable="true" enabled="true"
          focusable="true" focused="true" scrollable="false"
          checkable="false" checked="false" selected="false" password="false"
          bounds="[10,120][800,220]" />
    <node index="2" text="" resource-id="" class="android.widget.ScrollView"
          package="com.example.reader" clickable="false" enabled="true"
          focusable="false" focused="false" scrollable="true"
          checkable="false" checked="false" selected="false" password="false"
          bounds="[0,220][1080,1920]" />
  </node>
</hierarchy>
"""


def test_parse_observation_builds_compact_action_space() -> None:
    observation = parse_observation(XML, "emulator-5554")

    assert observation.package == "com.example.reader"
    assert observation.rotation == 0
    assert observation.observation_id
    assert len(observation.nodes) == 5
    assert {action.operation for action in observation.actions} == {
        "TAP",
        "TYPE_TEXT",
        "SCROLL",
        "DRAG",
        "GESTURE",
        "PRESS_ENTER",
        "BACK",
        "HOME",
        "RECENTS",
        "ROTATE_PORTRAIT",
        "ROTATE_LANDSCAPE",
        "WAIT",
        "DONE",
        "BLOCKED",
    }
    assert any(
        action.label == "Search" and action.operation == "TAP" for action in observation.actions
    )
    assert all(
        action.observation_id == observation.observation_id for action in observation.actions
    )
    assert all(
        action.id.startswith(f"{observation.observation_id}:") for action in observation.actions
    )
    assert any(action.operation == "TYPE_TEXT" for action in observation.actions)
    assert observation.fingerprint


def test_fingerprint_changes_when_visible_state_changes() -> None:
    changed = XML.replace('text="Search"', 'text="Library"')

    first = parse_observation(XML, "emulator-5554")
    second = parse_observation(changed, "emulator-5554")

    assert first.fingerprint != second.fingerprint


def test_action_uses_descendant_text_for_compose_container() -> None:
    child = (
        '<node index="0" text="Library" resource-id="" class="android.widget.TextView" '
        'package="com.example.reader" clickable="false" enabled="true" focusable="false" '
        'focused="false" scrollable="false" checkable="false" checked="false" '
        'selected="false" password="false" bounds="[20,20][200,90]" />'
    )
    xml = XML.replace(
        '<node index="0" text="Search" resource-id="app:id/search" class="android.widget.Button"',
        '<node index="0" text="" resource-id="" class="android.view.View"',
    ).replace(
        'bounds="[10,10][300,100]" />',
        f'bounds="[10,10][300,100]">{child}</node>',
        1,
    )

    observation = parse_observation(xml, "emulator-5554")

    assert any(
        action.operation == "TAP" and action.label == "Library" for action in observation.actions
    )


def test_disabled_and_zero_area_nodes_are_not_actions() -> None:
    xml = XML.replace('clickable="true" enabled="true"', 'clickable="true" enabled="false"')
    xml = xml.replace('bounds="[10,120][800,220]"', 'bounds="[10,120][10,220]"')

    observation = parse_observation(xml, "emulator-5554")

    assert not any(
        action.operation == "TAP" and action.label == "Search" for action in observation.actions
    )
    assert not any(action.operation == "TYPE_TEXT" for action in observation.actions)


def test_password_text_is_redacted_before_observation() -> None:
    xml = XML.replace('text="Search"', 'text="secret-value"').replace(
        'checked="false" selected="false" password="false"\n          bounds="[10,10][300,100]"',
        'checked="false" selected="false" password="true"\n          bounds="[10,10][300,100]"',
    )

    observation = parse_observation(xml, "emulator-5554")

    assert all(node.text != "secret-value" for node in observation.nodes)
    assert all("secret-value" not in action.label for action in observation.actions)


def test_password_content_description_is_redacted_before_observation() -> None:
    xml = XML.replace('content-desc=""', 'content-desc="secret-value"', 1).replace(
        'checked="false" selected="false" password="false"\n          bounds="[10,10][300,100]"',
        'checked="false" selected="false" password="true"\n          bounds="[10,10][300,100]"',
    )

    observation = parse_observation(xml, "emulator-5554")

    assert all(node.content_description != "secret-value" for node in observation.nodes)
    assert all("secret-value" not in action.label for action in observation.actions)


def test_video_surface_gets_a_tap_action_without_clickable() -> None:
    xml = XML.replace(
        '<node index="2" text="" resource-id="" class="android.widget.ScrollView"',
        '<node index="3" text="" resource-id="app:id/player_surface"'
        ' class="android.view.SurfaceView"'
        ' package="com.example.reader" clickable="false" enabled="true"'
        ' focusable="false" focused="false" scrollable="false"'
        ' checkable="false" checked="false" selected="false" password="false"'
        ' bounds="[0,0][2400,1080]" />\n'
        '    <node index="2" text="" resource-id="" class="android.widget.ScrollView"',
    )

    observation = parse_observation(xml, "emulator-5554")

    surface_taps = [
        action
        for action in observation.actions
        if action.operation == "TAP" and "Video surface" in action.label
    ]
    assert len(surface_taps) == 1
    assert "player_surface" in surface_taps[0].label
    gestures = [action for action in observation.actions if action.operation == "GESTURE"]
    assert "Gesture inside Video surface (player_surface)" in [action.label for action in gestures]


def test_zero_area_video_surface_is_not_an_action() -> None:
    xml = XML.replace(
        '<node index="2" text="" resource-id="" class="android.widget.ScrollView"',
        '<node index="3" text="" resource-id="" class="android.view.TextureView"'
        ' package="com.example.reader" clickable="false" enabled="true"'
        ' focusable="false" focused="false" scrollable="false"'
        ' checkable="false" checked="false" selected="false" password="false"'
        ' bounds="[0,0][0,0]" />\n'
        '    <node index="2" text="" resource-id="" class="android.widget.ScrollView"',
    )

    observation = parse_observation(xml, "emulator-5554")

    assert not any("Video surface" in action.label for action in observation.actions)


PINNED_DUMPSYS = "\n".join(
    [
        "ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)",
        "  * Task{65f465f #80 type=standard A=10225:com.example.reader U=0"
        " visible=true mode=pinned translucent=false sz=1}",
        "    mLastPausedActivity: ActivityRecord{1 u0 com.example.reader/.PlayerActivity t80}",
        "        mOverrideConfig={1.0 winConfig={ mBounds=Rect(440, 1959 - 1038, 2295)"
        " mAppBounds=Rect(440, 1959 - 1038, 2295) mWindowingMode=pinned}}",
        "  * Task{c04fa30 #79 type=standard A=10225:com.example.reader U=0"
        " visible=true mode=fullscreen translucent=false sz=1}",
        "        mOverrideConfig={1.0 winConfig={ mBounds=Rect(0, 0 - 1080, 2400)"
        " mWindowingMode=fullscreen}}",
    ]
)


def test_pinned_window_reads_package_and_bounds() -> None:
    assert pinned_window(PINNED_DUMPSYS) == (
        "com.example.reader",
        Bounds(left=440, top=1959, right=1038, bottom=2295),
    )


def test_pinned_window_is_none_without_a_pinned_task() -> None:
    assert pinned_window(PINNED_DUMPSYS.replace("mode=pinned", "mode=fullscreen")) is None


def test_pinned_window_gets_a_tap_action() -> None:
    pinned = ("com.example.reader", Bounds(left=440, top=1959, right=1038, bottom=2295))

    observation = parse_observation(XML, "emulator-5554", pinned=pinned)

    taps = [
        action
        for action in observation.actions
        if action.operation == "TAP" and "Picture-in-picture window" in action.label
    ]
    assert len(taps) == 1
    node = next(node for node in observation.nodes if node.id == taps[0].node_id)
    assert node.bounds == pinned[1]
    assert observation.package == parse_observation(XML, "emulator-5554").package


def test_pinned_window_gets_an_expand_action() -> None:
    pinned = ("com.example.reader", Bounds(left=440, top=1959, right=1038, bottom=2295))

    expands = [
        action
        for action in parse_observation(XML, "emulator-5554", pinned=pinned).actions
        if action.operation == "EXPAND_PIP"
    ]

    assert len(expands) == 1
    assert all(
        action.operation != "EXPAND_PIP"
        for action in parse_observation(XML, "emulator-5554").actions
    )


LONG_CLICKABLE_XML = XML.replace(
    'clickable="true" enabled="true"\n          focusable="true" focused="false"',
    'clickable="true" long-clickable="true" enabled="true"\n'
    '          focusable="true" focused="false"',
    1,
)


def test_long_clickable_node_gets_a_long_press_action() -> None:
    observation = parse_observation(LONG_CLICKABLE_XML, "emulator-5554")

    long_presses = [action for action in observation.actions if action.operation == "LONG_PRESS"]
    assert [(action.label, action.node_id) for action in long_presses] == [("Search", "node-2")]
    assert long_presses[0].id == f"{observation.observation_id}:long_press:node-2"


def test_node_without_long_clickable_gets_no_long_press_action() -> None:
    observation = parse_observation(XML, "emulator-5554")

    assert all(action.operation != "LONG_PRESS" for action in observation.actions)


SLIDER_XML = """<hierarchy rotation="0">
<node class="android.widget.SeekBar" package="com.example.reader" text="" content-desc=""
 clickable="false" focusable="true" enabled="true" bounds="[37,1154][1043,1270]" />
</hierarchy>"""


def test_slider_gets_a_drag_action() -> None:
    observation = parse_observation(SLIDER_XML, "emulator-5554")

    drags = [action for action in observation.actions if action.operation == "DRAG"]
    assert [action.node_id for action in drags] == ["node-1"]
    assert drags[0].id == f"{observation.observation_id}:drag:node-1"


def test_slider_gets_a_gesture_action() -> None:
    observation = parse_observation(SLIDER_XML, "emulator-5554")

    gestures = [action for action in observation.actions if action.operation == "GESTURE"]
    assert [action.node_id for action in gestures] == ["node-1"]


def _window(
    index: int,
    layer: int,
    active: bool,
    kind: str,
    package: str,
    text: str,
    bounds: str = "[0,0][1080,2400]",
) -> str:
    return (
        f'<window index="{index}" title="" bounds="{bounds}" active="{str(active).lower()}"'
        f' focused="false" id="{index}" layer="{layer}" type="{kind}"><hierarchy rotation="0">'
        f'<node index="0" text="{text}" class="android.widget.TextView" package="{package}"'
        ' clickable="true" enabled="true" bounds="[0,0][500,100]" /></hierarchy></window>'
    )


def _displays(*windows: str) -> str:
    return f'<displays><display id="0">{"".join(windows)}</display></displays>'


def test_merge_windows_adds_a_same_app_popup_above_the_active_window() -> None:
    xml = _displays(
        _window(0, 2, False, "TYPE_SYSTEM", "com.android.systemui", "Clock"),
        _window(1, 1, False, "TYPE_APPLICATION", "com.example.reader", "Serif"),
        _window(2, 0, True, "TYPE_APPLICATION", "com.example.reader", "Font"),
    )

    observation = parse_observation(merge_windows(xml) or "", "emulator-5554")

    assert [node.text for node in observation.nodes] == ["", "Font", "Serif"]
    assert [node.path for node in observation.nodes] == ["0", "0/0", "0/1"]
    assert {action.label for action in observation.actions if action.operation == "TAP"} == {
        "Font",
        "Serif",
    }


def test_merge_windows_skips_windows_below_or_from_other_apps() -> None:
    xml = _displays(
        _window(0, 3, False, "TYPE_APPLICATION", "com.other.app", "Other"),
        _window(1, 2, True, "TYPE_APPLICATION", "com.example.reader", "Dialog"),
        _window(2, 1, False, "TYPE_APPLICATION", "com.example.reader", "Behind"),
    )

    observation = parse_observation(merge_windows(xml) or "", "emulator-5554")

    assert [node.text for node in observation.nodes] == ["", "Dialog"]


def test_merge_windows_returns_none_without_an_active_window() -> None:
    xml = _displays(_window(0, 0, False, "TYPE_APPLICATION", "com.example.reader", "Font"))

    assert merge_windows(xml) is None
    assert merge_windows("not xml") is None


def test_merge_windows_leaves_out_the_picture_in_picture_window() -> None:
    xml = _displays(
        _window(
            0, 2, False, "TYPE_APPLICATION", "com.example.reader", "Player", "[600,1500][1050,1753]"
        ),
        _window(
            1, 1, False, "TYPE_APPLICATION", "com.example.reader", "Serif", "[100,900][700,1300]"
        ),
        _window(2, 0, True, "TYPE_APPLICATION", "com.example.reader", "Library"),
    )

    merged = merge_windows(xml, exclude=Bounds(left=598, top=1498, right=1050, bottom=1755))
    observation = parse_observation(merged or "", "emulator-5554")

    assert [node.text for node in observation.nodes] == ["", "Library", "Serif"]


SELECTED_NAV_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node text="" class="android.widget.FrameLayout" package="app" clickable="false"
        enabled="true" focusable="false" selected="false" bounds="[0,0][1080,2400]">
    <node text="Browse" class="android.widget.TextView" package="app" clickable="false"
          enabled="true" focusable="false" selected="false" bounds="[40,100][300,200]" />
    <node text="" class="android.view.View" package="app" clickable="true"
          enabled="true" focusable="true" selected="false" bounds="[0,2127][216,2337]">
      <node text="Anime" class="android.widget.TextView" package="app" clickable="false"
            enabled="true" focusable="false" selected="false" bounds="[55,2248][160,2301]" />
    </node>
    <node text="" class="android.view.View" package="app" clickable="false"
          enabled="true" focusable="true" selected="true" bounds="[648,2127][864,2337]">
      <node text="" class="android.view.View" package="app" clickable="false"
            enabled="true" focusable="false" selected="false" bounds="[682,2132][829,2258]" />
      <node text="Browse" class="android.widget.TextView" package="app" clickable="false"
            enabled="true" focusable="false" selected="false" bounds="[694,2248][817,2301]" />
    </node>
  </node>
</hierarchy>
"""


def test_selected_navigation_item_gets_a_tap_action() -> None:
    # Compose reports the selected bar item as selected and focusable, not clickable.
    observation = parse_observation(SELECTED_NAV_XML, "emulator-5554")
    taps = {a.label for a in observation.actions if a.operation == "TAP"}
    selected = next(n for n in observation.nodes if n.selected)

    assert taps == {"Anime", "Browse"}
    assert any(a.node_id == selected.id for a in observation.actions if a.operation == "TAP")


def test_selected_node_without_a_label_gets_no_tap_action() -> None:
    xml = SELECTED_NAV_XML.replace(
        'text="Browse" class="android.widget.TextView" package="app" clickable="false"\n'
        '            enabled="true" focusable="false" selected="false" bounds="[694',
        'text="" class="android.widget.TextView" package="app" clickable="false"\n'
        '            enabled="true" focusable="false" selected="false" bounds="[694',
    )
    assert xml != SELECTED_NAV_XML
    observation = parse_observation(xml, "emulator-5554")
    selected = next(n for n in observation.nodes if n.selected)

    assert not any(a.node_id == selected.id for a in observation.actions)
