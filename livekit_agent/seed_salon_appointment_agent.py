#!/usr/bin/env python3
"""Container-friendly wrapper for the salon appointment seed script."""

from __future__ import annotations

import runpy
from pathlib import Path
import sys


def main() -> int:
    candidates = [
        Path(__file__).resolve().parents[1] / "scripts" / "seed_salon_appointment_agent.py",
        Path("/app/scripts/seed_salon_appointment_agent.py"),
    ]
    for script in candidates:
        if script.exists():
            runpy.run_path(str(script), run_name="__main__")
            return 0
    print("Could not find scripts/seed_salon_appointment_agent.py", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
