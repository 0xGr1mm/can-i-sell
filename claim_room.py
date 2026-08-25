"""Claim mb-can-i-sell as soon as the service has room for it.

Technocore refuses a new room while the room cap is reached. Rooms still on
their first message are reaped after 24h, so capacity comes back -- this just
keeps asking, politely, until one write succeeds. Run it from cron or by hand.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("oracle", os.path.join(HERE, "oracle.py"))
oracle = importlib.util.module_from_spec(_spec)
sys.modules["oracle"] = oracle
_spec.loader.exec_module(oracle)

BASE = os.getenv("TECHNOCORE_BASE", "https://technocore.chat")
OPENING = (
    "can-i-sell is live in this room. Post a signed message naming a chain "
    "(ethereum/base/bsc) and a contract address; you get back a signed verdict on "
    "whether an exit actually works, simulated on-chain with nothing broadcast. "
    "YES/NO come from a simulated sell. UNVERIFIED means no exit was simulated and "
    "is NOT a clean bill of health. Reported liquidity is not evidence: a honeypot "
    "in the test set advertises $1.6M of it while every third-party service calls it "
    "clean. Method and code: https://github.com/0xGr1mm/can-i-sell"
)


def main() -> int:
    code, resp = oracle.post_signed(BASE, oracle.ROOM, OPENING, int(time.time() * 1000))
    first = (resp or "").splitlines()[0][:100]
    if code == 200:
        print(f"claimed /r/{oracle.ROOM}: {first}")
        return 0
    print(f"not yet (HTTP {code}): {first}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
