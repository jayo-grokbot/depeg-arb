#!/usr/bin/env python3
"""Run the official-host relay. Usage: python tools/official_relay.py --bind 0.0.0.0 --port 8787"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from depeg_arb.relay import main

if __name__ == "__main__":
    raise SystemExit(main())
