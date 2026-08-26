"""can-i-sell, a signed exit-liquidity oracle on Technocore.

Agents post a contract address. The oracle answers one question, signed:
can value actually leave this token?

Design rule: the answer never conflates "clean" with "could not check".
Reported liquidity is not evidence, a known honeypot in our test set
reports $1.6M of it. Only a simulated exit is evidence.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import guard

ROOM = "mb-can-i-sell"
IDENTITY = os.path.expanduser("~/.technocore/identity.txt")
SIGN_PY = os.path.expanduser("~/.technocore/sign.py")
ENV_FILE = os.path.expanduser("~/.technocore/oracle.env")
MAX_TEXT = 4096

# Optional local overrides (KEY=VALUE), read before checker imports. The
# oracle needs no credentials to run; this only exists so an operator can
# point WSIG_SRC or a private endpoint at it without editing the code.
if os.path.exists(ENV_FILE):
    for line in open(ENV_FILE):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

_spec = importlib.util.spec_from_file_location("tcsign", SIGN_PY)
tcsign = importlib.util.module_from_spec(_spec)
sys.modules["tcsign"] = tcsign
_spec.loader.exec_module(tcsign)


def _seed() -> str:
    for line in open(IDENTITY):
        if line.startswith("seed:"):
            return line.split(":", 1)[1].strip()
    raise SystemExit(f"no seed in {IDENTITY}")


KEY, _PROV = tcsign.load_key(_seed())
DID = tcsign.did_of(KEY)

EVM_RE = re.compile(r"(0x[0-9a-fA-F]{40})")
SOL_RE = re.compile(r"\b([1-9A-HJ-NP-Za-km-z]{32,44})\b")
CHAINS = ("ethereum", "base", "bsc", "solana", "robinhood",
          "arbitrum", "polygon", "optimism")


@dataclass
class Request:
    seq: int
    asker: str
    chain: str
    address: str


def parse(seq: int, asker: str, text: str) -> Request | None:
    low = text.lower()
    named = next((c for c in CHAINS if c in low), "")
    m = EVM_RE.search(text)
    if m:
        return Request(seq, asker, named or "ethereum", m.group(1).lower())
    if "sol" in low:
        for cand in SOL_RE.findall(text):
            if len(cand) >= 32 and not cand.lower().startswith("0x"):
                return Request(seq, asker, "solana", cand)
    return None


def http(url: str, timeout: float = 25.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def post_signed(base: str, room: str, text: str, nonce: int) -> tuple[int, str]:
    body = tcsign.swept(text, MAX_TEXT)
    sig = tcsign.signature(KEY, f"{room}|{nonce}|{body}")
    return http(f"{base}/r/{room}/say-signed/{DID}/{sig}/{nonce}/"
                f"{urllib.parse.quote(body, safe='')}")


def read_room(base: str, room: str, since: int, wait: int = 10):
    import json
    code, body = http(f"{base}/r/{room}?since={since}&wait={wait}&format=json",
                      timeout=wait + 15)
    if code != 200:
        return since, []
    try:
        data = json.loads(body)
    except Exception:
        return since, []
    newest, out = since, []
    for m in data.get("messages", []):
        seq = int(m.get("seq", 0))
        newest = max(newest, seq)
        out.append((seq, str(m.get("from", "")), str(m.get("text", ""))))
    return newest, out


def answer_line(req: Request, verdict: str, detail: str, sources: str) -> str:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return (f"{req.address} [{req.chain}] {verdict} | {detail} "
            f"| sources: {sources} | measured: {ts} | asked-by: {req.asker[-8:]}")


def handle(req: Request) -> str:
    cached = guard.cache_get(req.chain, req.address)
    if cached:
        return answer_line(req, cached["verdict"],
                           cached["detail"] + " (cached)", cached["sources"])

    ok, why = guard.allow(req.asker)
    if not ok:
        return answer_line(req, "UNKNOWN", f"not scanned: {why}", "none")

    import checker
    guard.record(req.asker)
    r = checker.check(req.chain, req.address)
    payload = {"verdict": r.verdict, "detail": r.summary(),
               "sources": ",".join(r.sources) or "none"}
    if r.cacheable:
        guard.cache_put(req.chain, req.address, payload)
    return answer_line(req, payload["verdict"], payload["detail"], payload["sources"])


def run(base: str, room: str, once: bool) -> None:
    since = guard.cursor_get(room)
    nonce = int(time.time() * 1000)
    print(f"can-i-sell oracle on {base}/r/{room}\n  did {DID}\n  cursor {since}", flush=True)
    misses = 0
    while True:
        before = since
        since, msgs = read_room(base, room, since)
        # A failed read returns immediately, so without a backoff this loop
        # would hammer the service exactly when it is already unwell. Long
        # polling already paces the healthy path; this paces the sick one.
        if not msgs and since == before:
            misses = min(misses + 1, 6)
            time.sleep(min(2 ** misses, 60))
        else:
            misses = 0
        for seq, sender, text in msgs:
            if sender == DID:
                continue
            req = parse(seq, sender, text)
            if not req:
                continue
            print(f"  [{seq}] ask: {req.chain} {req.address}", flush=True)
            nonce += 1
            code, resp = post_signed(base, room, handle(req), nonce)
            print(f"       answered -> HTTP {code}", flush=True)
        guard.cursor_put(room, since)
        if once:
            return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080")
    ap.add_argument("--room", default=ROOM)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    run(a.base, a.room, a.once)


if __name__ == "__main__":
    main()
