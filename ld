#!/usr/bin/env python3
"""Run this checkout's reld as the gnu linker (used through a compiler's `-B`)."""

import os
import sys
from pathlib import Path

target = Path(__file__).resolve().parent / "target"
release = target / "release" / "reld"
reld = release if os.access(release, os.X_OK) else target / "debug" / "reld"
os.execv(reld, [str(reld), "-flavor", "gnu", *sys.argv[1:]])
