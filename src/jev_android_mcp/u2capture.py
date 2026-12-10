"""Hierarchy capture through a persistent uiautomator2 server.

Stock `uiautomator dump` starts a new JVM and UiAutomation connection per call.
A uiautomator2 server keeps both alive, so a later dump takes about a tenth of a
second. One device handle is cached per serial for the life of the process and
connected on first use.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from .models import Bounds
from .state import merge_u2_windows

BACKEND_ENV = "JEV_CAPTURE_BACKEND"
RETRY_AFTER_FAILURE_SECONDS = 60.0
EMPTY_POLL_SECONDS = 0.15
EMPTY_LIMIT_SECONDS = 5.0

log = logging.getLogger(__name__)
T = TypeVar("T")

_DEVICES: dict[str, Any] = {}
_FAILED_AT: dict[str, float] = {}
_GUARD = threading.Lock()


def enabled(serial: str) -> bool:
    """Return whether captures for this serial should try uiautomator2."""

    if os.environ.get(BACKEND_ENV, "u2").strip().lower() == "stock":
        return False
    failed_at = _FAILED_AT.get(serial)
    return failed_at is None or time.monotonic() - failed_at >= RETRY_AFTER_FAILURE_SECONDS


def _connect(serial: str) -> Any:
    import uiautomator2  # type: ignore[import-untyped]

    return uiautomator2.connect(serial)


def _device(serial: str) -> Any:
    with _GUARD:
        device = _DEVICES.get(serial)
        if device is None:
            device = _connect(serial)
            _DEVICES[serial] = device
        return device


class _EmptyHierarchyError(Exception):
    """The active window has no root yet, as while an app starts."""


class _StillEmptyError(RuntimeError):
    """The window stayed rootless past the limit."""


def _is_empty_error(exc: Exception) -> bool:
    return type(exc).__name__ == "HierarchyEmptyError"


def _dump(serial: str, exclude: Bounds | None) -> str:
    device = _device(serial)
    try:
        everything = device.dump_hierarchy(root_in_active=False)
        active = device.dump_hierarchy(root_in_active=True)
    except Exception as exc:
        if _is_empty_error(exc):
            raise _EmptyHierarchyError(str(exc)) from exc
        raise
    merged = merge_u2_windows(everything, active, exclude)
    if merged is None:
        raise _EmptyHierarchyError("uiautomator2 returned no active window")
    return merged


def _until_populated(call: Callable[[], T]) -> T:
    """Retry while the active window has no root, without touching the server."""

    deadline = time.monotonic() + EMPTY_LIMIT_SECONDS
    while True:
        try:
            return call()
        except _EmptyHierarchyError as exc:
            if time.monotonic() >= deadline:
                raise _StillEmptyError(f"uiautomator2 capture failed: {exc}") from exc
            time.sleep(EMPTY_POLL_SECONDS)


def capture(serial: str, exclude: Bounds | None = None) -> str:
    """Return the merged hierarchy, raising on any failure so the caller can fall back.

    A window with no root yet is retried for a few seconds. Another tool can kill
    the server between two captures: any other failure drops the handle and
    retries once on a fresh connection before the caller falls back.
    """

    merged = ""
    for attempt in (1, 2):
        try:
            merged = _until_populated(lambda: _dump(serial, exclude))
            break
        except Exception as exc:
            with _GUARD:
                _DEVICES.pop(serial, None)
            if attempt == 1 and not isinstance(exc, _StillEmptyError):
                log.info("uiautomator2 capture failed on %s, reconnecting: %s", serial, exc)
                continue
            with _GUARD:
                _FAILED_AT[serial] = time.monotonic()
            if isinstance(exc, _StillEmptyError):
                raise
            raise RuntimeError(f"uiautomator2 capture failed: {exc}") from exc
    _FAILED_AT.pop(serial, None)
    return merged


def idle_hash(serial: str, idle_ms: int = 1000) -> str:
    """Wait for the UI to go idle on the device, then hash the active window alone.

    One RPC plus one active-window dump. It tells whether the screen changed,
    without the second dump and the popup merge of a full capture.
    """

    def probe() -> str:
        device = _device(serial)
        device.jsonrpc.waitForIdle(idle_ms)
        try:
            return str(device.dump_hierarchy(root_in_active=True))
        except Exception as exc:
            if _is_empty_error(exc):
                raise _EmptyHierarchyError(str(exc)) from exc
            raise

    try:
        xml = _until_populated(probe)
    except _StillEmptyError:
        raise
    except Exception as exc:
        with _GUARD:
            _DEVICES.pop(serial, None)
        raise RuntimeError(f"uiautomator2 probe failed: {exc}") from exc
    return hashlib.sha1(xml.encode()).hexdigest()


def release(serial: str) -> None:
    """Stop the server so the device's single UiAutomation connection is free.

    The next capture reconnects, which restarts the server.
    """

    with _GUARD:
        device = _DEVICES.pop(serial, None)
    if device is None:
        return
    try:
        device.stop_uiautomator()
    except Exception as exc:
        log.warning("could not stop the uiautomator2 server on %s: %s", serial, exc)
