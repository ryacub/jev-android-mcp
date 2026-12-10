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
from typing import Any

from .models import Bounds
from .state import merge_u2_windows

BACKEND_ENV = "JEV_CAPTURE_BACKEND"
RETRY_AFTER_FAILURE_SECONDS = 60.0

log = logging.getLogger(__name__)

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


def _dump(serial: str, exclude: Bounds | None) -> str | None:
    device = _device(serial)
    everything = device.dump_hierarchy(root_in_active=False)
    active = device.dump_hierarchy(root_in_active=True)
    return merge_u2_windows(everything, active, exclude)


def capture(serial: str, exclude: Bounds | None = None) -> str:
    """Return the merged hierarchy, raising on any failure so the caller can fall back.

    Another tool can kill the server between two captures. A failure drops the
    handle and retries once on a fresh connection before the caller falls back.
    """

    merged: str | None = None
    for attempt in (1, 2):
        try:
            merged = _dump(serial, exclude)
            break
        except Exception as exc:
            with _GUARD:
                _DEVICES.pop(serial, None)
            if attempt == 1:
                log.info("uiautomator2 capture failed on %s, reconnecting: %s", serial, exc)
                continue
            with _GUARD:
                _FAILED_AT[serial] = time.monotonic()
            raise RuntimeError(f"uiautomator2 capture failed: {exc}") from exc
    if merged is None:
        raise RuntimeError("uiautomator2 returned no active window")
    _FAILED_AT.pop(serial, None)
    return merged


def idle_hash(serial: str, idle_ms: int = 1000) -> str:
    """Wait for the UI to go idle on the device, then hash the active window alone.

    One RPC plus one active-window dump. It tells whether the screen changed,
    without the second dump and the popup merge of a full capture.
    """

    try:
        device = _device(serial)
        device.jsonrpc.waitForIdle(idle_ms)
        xml = device.dump_hierarchy(root_in_active=True)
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
