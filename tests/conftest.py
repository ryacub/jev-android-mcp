import pytest

from jev_android_mcp import u2capture


@pytest.fixture(autouse=True)
def stock_capture_by_default(monkeypatch):
    """Keep tests off real devices; capture tests opt in to the uiautomator2 backend."""

    monkeypatch.setenv(u2capture.BACKEND_ENV, "stock")
    monkeypatch.setattr(u2capture, "_DEVICES", {})
    monkeypatch.setattr(u2capture, "_FAILED_AT", {})
