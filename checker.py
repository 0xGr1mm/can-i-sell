"""On-chain exit-liquidity check.

ISOLATION: this module never reads production Alchemy keys. It uses only
ORACLE_ALCHEMY_KEY. When that is unset the own-chain sell simulation does
not run, and the verdict says so explicitly instead of quietly reporting
a clean bill of health.

Measured reason this matters: a known BSC honeypot (pool swap reverted for
6 distinct holders under our own simulation) is reported `clean` by every
third-party service we query. Third parties alone are not enough.
"""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass

import aiohttp

# The sell-simulation backend lives in the operator's own stack. Point WSIG_SRC
# at it to enable simulated verdicts. Without it the oracle still runs and still
# answers -- it simply never claims YES or NO, because it never simulated an
# exit. Any operator can drop in their own backend here; what this repo defines
# is the room protocol and the verdict taxonomy, not one particular scanner.
WSIG_SRC = os.getenv("WSIG_SRC", os.path.expanduser("~/wallet-signals/src"))
if os.path.isdir(WSIG_SRC):
    sys.path.insert(0, WSIG_SRC)

try:
    from wsig import safety, honeypot
    BACKEND = True
except Exception:                                   # noqa: BLE001 - optional
    safety = honeypot = None
    BACKEND = False

CHAIN_IDS = {"ethereum": 1, "base": 8453, "bsc": 56, "robinhood": 4663,
             "arbitrum": 42161, "polygon": 137, "optimism": 10}
NETWORKS = {"ethereum": "eth-mainnet", "base": "base-mainnet",
            "bsc": "bnb-mainnet", "robinhood": "robinhood-mainnet"}

ORACLE_KEY = (os.getenv("ORACLE_ALCHEMY_KEY") or "").strip()

# Verdicts, ordered by how much they claim.
NO = "NO"                # an exit was attempted and failed
RISKY = "RISKY"          # third parties flagged it
YES = "YES"              # simulated exit succeeded and nothing flagged it
UNVERIFIED = "UNVERIFIED"  # nothing flagged it, but no exit was ever simulated
UNKNOWN = "UNKNOWN"      # no source answered at all



# The scanner backend is an operator's own stack and may speak any language;
# this room does not. Map what it says into English, and pass anything
# unrecognised through unchanged rather than dropping it -- a reason we cannot
# translate is still a reason the asker should see.
import re as _re

_PHRASES = [
    (r"SATILAMIYOR", "CANNOT SELL"),
    (r"satis simulasyonu gecti", "simulated sell passed"),
    (r"havuz UniswapV2 degil \(V3/V4/Solidly\) — simule edilemez",
     "pool is not UniswapV2 (V3/V4/Solidly), cannot simulate"),
    (r"havuzda token yok", "pool holds none of this token"),
    (r"havuz okunamadi", "pool could not be read"),
    (r"sahip listesi alinamadi", "holder list unavailable"),
    (r"bakiyesi olan sahip bulunamadi", "no holder with a balance found"),
    (r"tek sahipte basarisiz", "failed for a single holder"),
    (r"yetersiz", "insufficient"),
    (r"(\d+) ayri sahipte", r"for \1 distinct holders"),
    (r"havuz swap'i revert etti", "the pool swap reverted"),
    (r"havuza transfer revert etti", "the transfer into the pool reverted"),
    (r"Bilgi: token mintlenebilir", "note: token is mintable"),
    (r"Kontrat kaynak kodu kapali", "contract source is closed"),
    (r"LP kilitli/yakilmis degil", "LP is not locked or burned"),
    (r"Ilk 10 cuzdan arzin %(\d+)'ini tutuyor", r"top 10 wallets hold \1% of supply"),
    (r"Satis vergisi %(\d+)", r"sell tax \1%"),
    (r"\(dogrulanmadi\)", "(unconfirmed)"),
    (r"\(simulasyon\)", "(simulated)"),
    (r"desteklenmiyor", "unsupported"),
    (r"simulasyon hatasi", "simulation error"),
]


def _en(text: str) -> str:
    for pat, rep in _PHRASES:
        text = _re.sub(pat, rep, text)
    return text


@dataclass
class Result:
    verdict: str
    level: str
    reasons: list
    sim_verdict: bool | None
    sim_note: str
    sim_tax: float
    liquidity: float | None
    sources: list

    def summary(self) -> str:
        bits = []
        if self.sim_verdict is True:
            bits.append(f"simulated exit ok (sell tax {self.sim_tax:.1f}%)")
        elif self.sim_verdict is False:
            bits.append(f"simulated exit FAILED: {self.sim_note[:60]}")
        else:
            bits.append(f"no exit simulated ({self.sim_note[:50]})")
        if self.reasons:
            bits.append("; ".join(self.reasons)[:90])
        if self.liquidity is not None:
            bits.append(f"reported liquidity ${self.liquidity:,.0f}")
        return " | ".join(bits)


def _rpc(session: aiohttp.ClientSession, chain: str):
    net = NETWORKS.get(chain)
    if not ORACLE_KEY or not net:
        return None
    url = f"https://{net}.g.alchemy.com/v2/{ORACLE_KEY}"

    async def rpc(method: str, params: list):
        async with session.post(url, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        }, timeout=25) as r:
            body = await r.json()
        if "error" in body:
            raise RuntimeError(str(body["error"])[:120])
        return body.get("result")

    return rpc


def _decide(risk_level: str, risk_checked: bool, sim: bool | None) -> str:
    """The own simulation outranks third parties: it attempts the actual exit."""
    if sim is False:
        return NO
    if risk_checked and risk_level in ("high", "critical"):
        return RISKY
    if sim is True:
        return YES
    if risk_checked:
        # Nothing flagged it, but nobody tried to sell. Not a clean bill.
        return UNVERIFIED
    return UNKNOWN



# DexScreener labels chains with its own ids. The oracle is asked about ONE
# chain, so a pair from a different chain must never be used: simulating an
# exit against a pool address that does not exist on the queried chain makes
# every token look unsellable. That bug produced NO for USDC.
DS_CHAIN = {"ethereum": "ethereum", "base": "base", "bsc": "bsc",
            "arbitrum": "arbitrum", "polygon": "polygon",
            "optimism": "optimism", "solana": "solana"}


async def _best_pair(session: aiohttp.ClientSession, chain: str, address: str):
    """Highest-liquidity pair for `address` ON `chain`. (pair, liq, dex, txns)."""
    want = DS_CHAIN.get(chain)
    if not want:
        return "", None, "", None, f"{chain} has no DexScreener id"
    url = f"https://api.dexscreener.com/latest/dex/tokens/{address}"
    for attempt in range(3):
        try:
            async with session.get(url, timeout=20) as r:
                if r.status == 429:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                if r.status != 200:
                    return "", None, "", None, f"DexScreener HTTP {r.status}"
                # content_type=None: the service sometimes answers JSON under a
                # non-JSON content type, and a hard failure there would look
                # like "no pool" — which silently becomes "cannot sell".
                data = await r.json(content_type=None)
            break
        except Exception as e:
            if attempt == 2:
                return "", None, "", None, f"pool lookup failed: {type(e).__name__}"
            await asyncio.sleep(2 * (attempt + 1))
    else:
        return "", None, "", None, "DexScreener rate limited"
    pairs = [p for p in (data.get("pairs") or [])
             if str(p.get("chainId", "")).lower() == want
             and str(p.get("baseToken", {}).get("address", "")).lower() == address.lower()]
    if not pairs:
        return "", None, "", None, f"no {chain} pair on DexScreener"
    best = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
    return (best.get("pairAddress", ""),
            (best.get("liquidity") or {}).get("usd"),
            best.get("dexId", ""), best.get("txns") or {}, "")


async def _run(chain: str, address: str) -> Result:
    kind = "solana" if chain == "solana" else "evm"
    cid = CHAIN_IDS.get(chain)
    async with aiohttp.ClientSession() as s:
        pair, liq, dex, txns, info_err = await _best_pair(s, chain, address)
        rpc = _rpc(s, chain)

        if not BACKEND:
            return Result(verdict=UNKNOWN, level="clean", reasons=[],
                          sim_verdict=None,
                          sim_note="no scanner backend (set WSIG_SRC)",
                          sim_tax=0.0, liquidity=liq,
                          sources=([f"dexscreener:{dex}"] if pair else []))

        risk = await safety.scan(
            s, kind, cid, address, chain_name=chain,
            txns=txns, pair=pair, rpc=rpc,
        )

        # Pool-type gate. The simulator speaks UniswapV2 `swap(uint,uint,address,bytes)`
        # only. On a V3/V4/Solidly pool that selector reverts with empty data no
        # matter how healthy the token is, which read as "cannot sell" for every
        # token we tried, including USDC. Measured 2026-08-25: both a USDT-BSC
        # pool and a known honeypot resolved to V3 and both returned that false NO.
        is_v2 = False
        if rpc and pair:
            try:
                res = await rpc("eth_call", [{"to": pair, "data": "0x0902f1ac"}, "latest"])
                is_v2 = bool(res) and res != "0x"
            except Exception:
                is_v2 = False

        sim_v, sim_note, sim_tax = None, "", 0.0
        if rpc and pair and is_v2 and chain in honeypot.SUPPORTED:
            try:
                sim_v, sim_note, sim_tax = await honeypot.Simulator(rpc, chain).can_sell(address, pair)
            except Exception as e:
                sim_note = f"simulation error: {str(e)[:70]}"
        elif not ORACLE_KEY:
            sim_note = "ORACLE_ALCHEMY_KEY unset, simulation DID NOT RUN"
        elif pair and not is_v2:
            sim_note = f"deepest {chain} pool ({dex}) is not UniswapV2; exit NOT simulated"
        elif not pair:
            sim_note = info_err or "no pool address found"
        else:
            sim_note = f"{chain} unsupported by the simulator"

        sources = []
        if risk.checked:
            sources.append("third-party")
        if sim_v is not None:
            sources.append("own-sim")
        if pair:
            sources.append(f"dexscreener:{dex}")

        return Result(
            verdict=_decide(risk.level, risk.checked, sim_v),
            level=risk.level, reasons=[_en(r) for r in risk.reasons],
            sim_verdict=sim_v, sim_note=_en(sim_note), sim_tax=sim_tax,
            liquidity=liq,
            sources=sources,
        )


def check(chain: str, address: str) -> Result:
    return asyncio.run(_run(chain, address))


if __name__ == "__main__":
    print(f"ORACLE_ALCHEMY_KEY: {'set' if ORACLE_KEY else 'UNSET (simulation off)'}\n")
    for chain, addr, label in [
        ("base", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "USDC (known good)"),
        ("bsc",  "0x02fca66c1d1afb4e2a7884261eb00f63598a7436", "known honeypot"),
    ]:
        r = check(chain, addr)
        print(f"{label} [{chain}]  ->  {r.verdict}")
        print(f"  sources: {','.join(r.sources) or 'none'}")
        print(f"  {r.summary()[:120]}\n")
