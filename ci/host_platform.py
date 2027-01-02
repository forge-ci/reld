"""The one place the CI scripts ask which operating system they run on."""

from __future__ import annotations

import platform
import sys


def name() -> str:
    """Python's name for the host, such as ``linux``, ``win32`` or ``darwin``."""
    return sys.platform


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_windows() -> bool:
    return sys.platform == "win32"


def is_macos() -> bool:
    return sys.platform == "darwin"


def system_name() -> str:
    """The operating system's own name, such as ``Linux`` or ``Windows``."""
    return platform.system()
