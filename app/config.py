from __future__ import annotations

import sys
from pathlib import Path

APP_NAME = "FloatTicker 桌面行情牌"
APP_SHORT = "FloatTicker"
VERSION = "1.0.0"

RESOURCE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def resource_path(*parts: str) -> Path:
    return RESOURCE_ROOT.joinpath(*parts)
