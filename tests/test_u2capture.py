import logging
import xml.etree.ElementTree as ET

import pytest

from jev_android_mcp import toast, u2capture
from jev_android_mcp.adb import AdbClient
from jev_android_mcp.models import Bounds
from jev_android_mcp.state import merge_u2_windows, merge_windows, parse_observation

SERIAL = "emulator-5554"


def _root(package: str, bounds: str, *texts: str, extra: str = "") -> str:
    children = "".join(
        f'<node text="{text}" class="android.widget.TextView" package="{package}"'
        f' bounds="{bounds}" clickable="true" />'
        for text in texts
    )
    return (
        f'<node class="android.widget.FrameLayout" package="{package}" bounds="{bounds}"{extra}>'
        f"{children}</node>"
    )


APP = _root("a", "[0,0][1080,2400]", "Main")
POPUP = _root("a", "[100,200][500,600]", "Item one", "Item two")
BAR = _root("sys", "[0,0][1080,128]", "Clock")


def _hierarchy(*roots: str) -> str:
    return "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n" + (
        f'<hierarchy rotation="0">{"".join(roots)}</hierarchy>'
    )


def _stock_windows(*windows: tuple[bool, int, str, str]) -> str:
    body = "".join(
        f'<window active="{str(active).lower()}" layer="{layer}" type="{kind}">'
        f'<hierarchy rotation="0">{root}</hierarchy></window>'
        for active, layer, kind, root in windows
    )
    return f"<displays><display id=\"0\">{body}</display></displays>"


def _observed(xml: str) -> list[tuple[str, str]]:
    observation = parse_observation(xml, SERIAL)
    return [(node.path, node.label) for node in observation.nodes]


class FakeDevice:
    def __init__(self, everything: str, active: str) -> None:
        self.everything = everything
        self.active = active
        self.dumps = 0
        self.stopped = False

    def dump_hierarchy(self, root_in_active: bool = False) -> str:
        self.dumps += 1
        return self.active if root_in_active else self.everything

    def stop_uiautomator(self) -> None:
        self.stopped = True


def test_u2_merge_matches_the_stock_merge() -> None:
    stock = merge_windows(
        _stock_windows(
            (False, 2, "TYPE_SYSTEM", BAR),
            (False, 1, "TYPE_APPLICATION", POPUP),
            (True, 0, "TYPE_APPLICATION", APP),
        )
    )
    u2 = merge_u2_windows(_hierarchy(BAR, POPUP, APP), _hierarchy(APP))

    assert stock is not None and u2 is not None
    assert _observed(u2) == _observed(stock)
    assert "Item two" in u2 and "Clock" not in u2


def test_u2_merge_skips_the_pip_window_and_other_apps() -> None:
    pip = _root("a", "[700,100][1000,400]", "Mini player")
    pip_bounds = Bounds(left=700, top=100, right=1000, bottom=400)
    merged = merge_u2_windows(_hierarchy(pip, BAR, APP), _hierarchy(APP), pip_bounds)

    assert merged is not None
    assert "Mini player" not in merged and "Clock" not in merged and "Main" in merged


def test_u2_merge_blanks_range_widget_values() -> None:
    bar = '<node class="android.widget.ProgressBar" package="a" bounds="[0,0][9,9]" text="0.5" />'
    merged = merge_u2_windows(_hierarchy(bar), _hierarchy(bar))

    assert merged is not None
    assert ET.fromstring(merged).find(".//node").attrib["text"] == ""


def test_u2_merge_needs_an_active_window() -> None:
    assert merge_u2_windows(_hierarchy(APP), '<hierarchy rotation="0" />') is None
    assert merge_u2_windows("not xml", _hierarchy(APP)) is None


def _use_device(monkeypatch, device: FakeDevice) -> list[str]:
    connects: list[str] = []

    def connect(serial: str) -> FakeDevice:
        connects.append(serial)
        return device

    monkeypatch.setattr(u2capture, "_connect", connect)
    return connects


def test_u2_is_the_default_backend_and_the_handle_is_cached(monkeypatch) -> None:
    monkeypatch.delenv(u2capture.BACKEND_ENV)
    device = FakeDevice(_hierarchy(APP), _hierarchy(APP))
    connects = _use_device(monkeypatch, device)
    client = AdbClient(SERIAL)
    monkeypatch.setattr(client, "run", lambda *a, **k: pytest.fail("stock path used"))

    first = client.ui_hierarchy_xml()
    second = client.ui_hierarchy_xml()

    assert first == second
    assert "Main" in first
    assert connects == [SERIAL]
    assert device.dumps == 4


def test_env_override_forces_the_stock_path(monkeypatch) -> None:
    monkeypatch.setenv(u2capture.BACKEND_ENV, "stock")
    monkeypatch.setattr(u2capture, "_connect", lambda serial: pytest.fail("u2 used"))
    client = AdbClient(SERIAL)
    plain = '<hierarchy rotation="0"><node text="Plain" /></hierarchy>'
    monkeypatch.setattr(client, "run", lambda args, timeout=20.0: plain)

    assert client.ui_hierarchy_xml() == plain


def test_u2_failure_falls_back_to_stock_with_a_warning_then_backs_off(
    monkeypatch, caplog
) -> None:
    monkeypatch.delenv(u2capture.BACKEND_ENV)

    attempts: list[str] = []

    def connect(serial: str):
        attempts.append(serial)
        raise RuntimeError("server did not start")

    monkeypatch.setattr(u2capture, "_connect", connect)
    client = AdbClient(SERIAL)
    plain = '<hierarchy rotation="0"><node text="Plain" /></hierarchy>'
    monkeypatch.setattr(client, "run", lambda args, timeout=20.0: plain)

    with caplog.at_level(logging.WARNING):
        assert client.ui_hierarchy_xml() == plain
        assert client.ui_hierarchy_xml() == plain

    assert "falling back to the stock uiautomator dump" in caplog.text
    assert attempts == [SERIAL, SERIAL]


def test_u2_dump_error_drops_the_handle_and_retries_after_the_backoff(monkeypatch) -> None:
    monkeypatch.delenv(u2capture.BACKEND_ENV)
    device = FakeDevice(_hierarchy(APP), _hierarchy(APP))

    def broken(root_in_active: bool = False) -> str:
        raise ConnectionError("gone")

    monkeypatch.setattr(device, "dump_hierarchy", broken)
    connects = _use_device(monkeypatch, device)

    with pytest.raises(RuntimeError):
        u2capture.capture(SERIAL)
    assert not u2capture.enabled(SERIAL)

    monkeypatch.setattr(u2capture, "RETRY_AFTER_FAILURE_SECONDS", 0.0)
    assert u2capture.enabled(SERIAL)
    assert connects == [SERIAL, SERIAL]
    assert SERIAL not in u2capture._DEVICES


def test_a_dead_server_is_reconnected_once_before_falling_back(monkeypatch) -> None:
    monkeypatch.delenv(u2capture.BACKEND_ENV)
    dead = FakeDevice(_hierarchy(APP), _hierarchy(APP))
    alive = FakeDevice(_hierarchy(APP), _hierarchy(APP))

    def killed(root_in_active: bool = False) -> str:
        raise ConnectionError("server killed")

    monkeypatch.setattr(dead, "dump_hierarchy", killed)
    handles = [dead, alive]
    connects: list[str] = []

    def connect(serial: str) -> FakeDevice:
        connects.append(serial)
        return handles.pop(0)

    monkeypatch.setattr(u2capture, "_connect", connect)

    assert "Main" in u2capture.capture(SERIAL)

    assert connects == [SERIAL, SERIAL]
    assert u2capture._DEVICES[SERIAL] is alive
    assert u2capture.enabled(SERIAL)


def test_stock_fallback_releases_the_u2_server_first(monkeypatch) -> None:
    device = FakeDevice(_hierarchy(APP), _hierarchy(APP))
    _use_device(monkeypatch, device)
    u2capture.capture(SERIAL)
    client = AdbClient(SERIAL)
    plain = '<hierarchy rotation="0"><node text="Plain" /></hierarchy>'
    monkeypatch.setattr(client, "run", lambda args, timeout=20.0: plain)

    client.ui_hierarchy_xml()

    assert device.stopped
    assert SERIAL not in u2capture._DEVICES


def test_toast_capture_stops_the_u2_server_before_arming(monkeypatch) -> None:
    device = FakeDevice(_hierarchy(APP), _hierarchy(APP))
    _use_device(monkeypatch, device)
    u2capture.capture(SERIAL)
    client = AdbClient(SERIAL)
    seen = []

    def automation_active(_client) -> bool:
        seen.append(device.stopped)
        return True

    monkeypatch.setattr(toast, "_automation_active", automation_active)

    with pytest.raises(Exception, match="already active"):
        toast.capture_toast(client, "a", lambda: None, 1.0)

    assert seen == [True]
    assert SERIAL not in u2capture._DEVICES
    monkeypatch.setattr(u2capture, "_connect", lambda serial: device)
    assert u2capture.capture(SERIAL)


class HierarchyEmptyError(Exception):
    pass


def _starting_app(monkeypatch, empty_dumps: int) -> tuple[FakeDevice, list[str]]:
    monkeypatch.delenv(u2capture.BACKEND_ENV)
    monkeypatch.setattr(u2capture, "EMPTY_POLL_SECONDS", 0.0)
    device = FakeDevice(_hierarchy(APP), _hierarchy(APP))
    real = device.dump_hierarchy
    left = [empty_dumps]

    def dump(root_in_active: bool = False) -> str:
        if left[0] > 0:
            left[0] -= 1
            raise HierarchyEmptyError("dump hierarchy is empty")
        return real(root_in_active)

    monkeypatch.setattr(device, "dump_hierarchy", dump)
    return device, _use_device(monkeypatch, device)


def test_an_empty_hierarchy_while_the_app_starts_is_polled_not_failed(monkeypatch) -> None:
    device, connects = _starting_app(monkeypatch, empty_dumps=5)

    assert "Main" in u2capture.capture(SERIAL)

    assert connects == [SERIAL]
    assert not device.stopped
    assert u2capture._DEVICES[SERIAL] is device
    assert u2capture.enabled(SERIAL)


def test_a_rootless_active_dump_is_polled_too(monkeypatch) -> None:
    monkeypatch.delenv(u2capture.BACKEND_ENV)
    monkeypatch.setattr(u2capture, "EMPTY_POLL_SECONDS", 0.0)
    device = FakeDevice(_hierarchy(APP), _hierarchy())
    connects = _use_device(monkeypatch, device)
    real = device.dump_hierarchy

    def dump(root_in_active: bool = False) -> str:
        if device.dumps >= 6:
            device.active = _hierarchy(APP)
        return real(root_in_active)

    monkeypatch.setattr(device, "dump_hierarchy", dump)
    assert "Main" in u2capture.capture(SERIAL)
    assert connects == [SERIAL]


def test_an_hierarchy_that_stays_empty_fails_after_the_limit(monkeypatch) -> None:
    _, connects = _starting_app(monkeypatch, empty_dumps=10**9)
    monkeypatch.setattr(u2capture, "EMPTY_LIMIT_SECONDS", 0.05)

    with pytest.raises(RuntimeError, match="empty"):
        u2capture.capture(SERIAL)

    assert connects == [SERIAL]
    assert not u2capture.enabled(SERIAL)


def test_the_idle_probe_polls_an_empty_hierarchy_too(monkeypatch) -> None:
    device, _ = _starting_app(monkeypatch, empty_dumps=3)
    device.jsonrpc = type("Rpc", (), {"waitForIdle": lambda self, ms: None})()

    assert u2capture.idle_hash(SERIAL)
    assert not device.stopped
