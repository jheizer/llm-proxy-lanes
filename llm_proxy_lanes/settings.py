"""Central configuration, loaded from .env (repo root) via a stdlib loader.

Everything site-specific lives in .env; the package itself is generic.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Minimal stdlib .env loader (no python-dotenv dependency).
_env_file = ROOT / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))


def _json_env(name: str, default: str) -> dict:
    try:
        return json.loads(os.environ.get(name, default))
    except Exception:
        return json.loads(default)


UPSTREAM = os.environ.get("UPSTREAM", "http://127.0.0.1:8080").rstrip("/")

ADMIT_TICK = 0.5  # fallback wake-up for the admission loop (s); admission is event-driven
# Hold a LOWER-priority lane (bigger number) this long before it may take a slot,
# when a higher-priority lane is running or just finished — gives that level a
# chance to queue the next request of its own conversation before background work
# jumps in. 0 disables the gate. Same or higher priority never waits on this.
YIELD_DELAY = max(0.0, float(os.environ.get("YIELD_DELAY", "1")))
WS_PUSH = float(os.environ.get("WS_PUSH", "0.75"))
SLOT_TOTAL = max(1, int(os.environ.get("SLOT_TOTAL", "1")))

LANE_COUNT = int(os.environ.get("LANE_COUNT", "10"))
LANES = list(range(1, LANE_COUNT + 1))
DEFAULT_LANE = int(os.environ.get("DEFAULT_LANE", "5"))

# Lane number -> display name on the dashboard.
LANE_NAMES: dict = {int(k): v for k, v in
                    _json_env("LANE_NAMES", '{"1": "HIGH", "10": "LOW"}').items()}
