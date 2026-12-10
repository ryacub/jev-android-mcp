"""Write evidence screenshots to a host path under an allowed directory."""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
from pathlib import Path
from typing import Any

SCREENSHOT_DIR_ENV = "JEV_SCREENSHOT_DIR"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def allowed_roots() -> list[Path]:
    roots = [Path("/tmp").resolve()]
    extra = os.environ.get(SCREENSHOT_DIR_ENV, "").strip()
    if extra:
        roots.append(Path(extra).resolve())
    return roots


def check_path(path: str) -> Path:
    """Return the resolved target path, or raise ValueError if it is not allowed."""

    if not isinstance(path, str) or not path.strip():
        raise ValueError("screenshot path must be a non-empty string")
    target = Path(path)
    if not target.is_absolute() or target.suffix.lower() != ".png":
        raise ValueError("screenshot path must be an absolute path ending in .png")
    if target.is_symlink():
        raise ValueError("screenshot path must not be a symbolic link")
    resolved = target.resolve()
    roots = allowed_roots()
    if not any(resolved.is_relative_to(root) for root in roots):
        names = ", ".join(["/tmp", *([os.environ[SCREENSHOT_DIR_ENV]] if len(roots) > 1 else [])])
        raise ValueError(f"screenshot path must be under {names}")
    return resolved


def write_png(path: str, data: bytes) -> dict[str, Any]:
    """Write PNG bytes to an allowed path; return only the path, size, and hash."""

    target = check_path(path)
    if not data.startswith(PNG_SIGNATURE) or len(data) < 24:
        raise ValueError("the device did not return a PNG image")
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    width, height = struct.unpack(">II", data[16:24])
    return {
        "path": str(target),
        "bytes": len(data),
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
