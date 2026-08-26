"""On-chain exit-liquidity check.

No API key. The chain is reached through public RPC endpoints that expose
`eth_simulateV1`, verified to return the same verdict and the same measured
sell tax as a paid endpoint on the same token.

What that costs: holder discovery. A paid endpoint offers an indexed transfer
history; a public one offers `eth_getLogs` over a bounded recent window. So
holders are found by walking Transfer logs back in small windows, which covers
tokens minutes-to-hours old (the ones these rooms actually carry) and runs out
on quiet or older ones. When it runs out the answer is UNVERIFIED, never a
quiet clean.
"""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass

import aiohttp

# The sell-simulation backend lives in the operator's own stack. Point WSIG_SRC
# at it to enable simulated verdicts. Without it the oracle still runs and still
# answers, it simply never claims YES or NO, because it never simulated an exit.
WSIG_SRC = os.getenv("WSIG_SRC", os.path.expanduser("~/wallet-signals/src"))
if os.path.isdir(WSIG_SRC):
    sys.path.insert(0, WSIG_SRC)

try:
    from wsig import safety, honeypot
    BACKEND = True
except Exception:                                   # noqa: BLE001 - optional
    safety = honeypot = None
    BACKEND = False

CHAIN_IDS = {"ethereum": 1, "base": 8453, "bsc": 56,
             "arbitrum": 42161, "polygon": 137, "optimism": 10}

# Public, keyless, and checked for eth_simulateV1 support. First entry wins;
# the rest are there because a free endpoint is allowed to have a bad day.
ENDPOINTS = {
    "ethereum": ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"],
    "base": ["https://base-rpc.publicnode.com", "https://mainnet.base.org"],
    "bsc": ["https://bsc-rpc.publicnode.com", "https://1rpc.io/bnb"],
}

# publicnode answers 403 to the default client user agent. Identify honestly.
UA = "can-i-sell/0.1 (+https://github.com/0xGr1mm/can-i-sell)"

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LOG_WINDOW = 900        # one eth_getLogs request; public limit is ~1000
LOG_WINDOWS_BACK = 6    # ~5400 blocks; beyond that the free tier calls it archive

# Verdicts, ordered by how much they claim.
NO = "NO"
RISKY = "RISKY"
YES = "YES"
UNVERIFIED = "UNVERIFIED"
UNKNOWN = "UNKNOWN"

DS_CHAIN = {"ethereum": "ethereum", "base": "base", "bsc": "bsc",
            "arbitrum": "arbitrum", "polygon": "polygon",
            "optimism": "optimism", "solana": "solana"}

import re as _re

_PHRASES = [
    (r"SATILAMIYOR", "CANNOT SELL"),
    (r"satis simulasyonu gecti", "simulated sell passed"),
    (r"havuz UniswapV2 degil \(V3/V4/Solidly\), simule edilemez",
     "pool is not UniswapV2 (V3/V4/Solidly), cannot simulate"),
    (r"havuzda token yok", "pool holds none of this token"),
    (r"havuz okunamadi", "pool could not be read"),
    (r"sahip listesi alinamadi", "holder list unavailable"),
    (r"bakiyesi olan sahip bulunamadi",
     "no holder with a balance in the recent-log window"),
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
    """The backend may speak any language; this room does not. Unrecognised
    text passes through unchanged: a reason we cannot translate is still a
    reason the asker should see."""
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

    @property
    def cacheable(self) -> bool:
        """A transient failure must not be remembered as an answer.

        Caching "DexScreener rate limited" for ten minutes turns one blip into
        ten minutes of UNVERIFIED for that token, which is exactly the window
        an asker is most likely to retry in.
        """
        if self.verdict == UNKNOWN:
            return False
        transient = ("rate limited", "lookup failed", "could not be read",
                     "HTTP ", "simulation error", "no endpoint answered")
        return not any(t in self.sim_note for t in transient)

    def summary(self) -> str:
        bits = []
        if self.sim_verdict is True:
            bits.append(f"simulated exit ok (sell tax {self.sim_tax:.1f}%)")
        elif self.sim_verdict is False:
            bits.append(f"simulated exit FAILED: {self.sim_note[:60]}")
        else:
            bits.append(f"no exit simulated ({self.sim_note[:60]})")
        if self.reasons:
            bits.append("; ".join(self.reasons)[:90])
        if self.liquidity is not None:
            bits.append(f"reported liquidity ${self.liquidity:,.0f}")
        return " | ".join(bits)


def _rpc(session: aiohttp.ClientSession, chain: str):
    """A caller for the public endpoints of `chain`, failing over in order."""
    urls = ENDPOINTS.get(chain) or []
    if not urls:
        return None

    async def rpc(method: str, params: list):
        last = None
        for url in urls:
            try:
                async with session.post(
                    url,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    headers={"user-agent": UA},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    body = await r.json(content_type=None)
                if "error" in body:
                    raise RuntimeError(str(body["error"])[:120])
                return body.get("result")
            except Exception as e:                  # noqa: BLE001 - try the next one
                last = e
        raise last if last else RuntimeError("no endpoint answered")

    return rpc


if BACKEND:
    class PublicSimulator(honeypot.Simulator):
        """Holder discovery without a proprietary transfer index.

        The base class asks for an indexed transfer history, which no keyless
        endpoint offers. Transfer logs give the same answer for young tokens,
        as long as they are read in windows small enough for a free tier to
        serve: one request per window, walking back until enough candidates
        are found or the provider refuses the depth as archive.
        """

        async def _holders(self, token: str, pair: str) -> list[str]:
            head = int(await self.rpc("eth_blockNumber", []), 16)
            out: list[str] = []
            seen = {pair.lower(), self.probe.lower(), "0x" + "0" * 40}
            for step in range(LOG_WINDOWS_BACK):
                hi = head - step * LOG_WINDOW
                lo = max(0, hi - LOG_WINDOW)
                try:
                    logs = await self.rpc("eth_getLogs", [{
                        "fromBlock": hex(lo), "toBlock": hex(hi),
                        "address": token, "topics": [TRANSFER_TOPIC]}])
                except Exception:
                    break                            # depth refused: stop, do not spin
                for entry in reversed(logs or []):
                    topics = entry.get("topics") or []
                    if len(topics) < 3:
                        continue
                    who = "0x" + topics[2][-40:]
                    if who.lower() in seen:
                        continue
                    seen.add(who.lower())
                    out.append(who)
                if len(out) >= 48:
                    break
            return out


def _decide(risk_level: str, risk_checked: bool, sim: bool | None) -> str:
    """The simulation outranks third parties: it attempts the actual exit."""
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


async def _best_pair(session: aiohttp.ClientSession, chain: str, address: str):
    """Highest-liquidity pair for `address` ON `chain`. (pair, liq, dex, txns, err).

    DexScreener labels chains with its own ids. The oracle is asked about ONE
    chain, so a pair from a different chain must never be used: simulating an
    exit against a pool address that does not exist on the queried chain makes
    every token look unsellable.
    """
    want = DS_CHAIN.get(chain)
    if not want:
        return "", None, "", None, f"{chain} has no DexScreener id"
    url = f"https://api.dexscreener.com/latest/dex/tokens/{address}"
    data = None
    for attempt in range(3):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                if r.status != 200:
                    return "", None, "", None, f"DexScreener HTTP {r.status}"
                # content_type=None: the service sometimes answers JSON under a
                # non-JSON content type, and a hard failure there would look
                # like "no pool", which silently becomes "cannot sell".
                data = await r.json(content_type=None)
            break
        except Exception as e:                       # noqa: BLE001
            if attempt == 2:
                return "", None, "", None, f"pool lookup failed: {type(e).__name__}"
            await asyncio.sleep(2 * (attempt + 1))
    if data is None:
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
    async with aiohttp.ClientSession() as session:
        pair, liq, dex, txns, pair_err = await _best_pair(session, chain, address)
        sources = [f"dexscreener:{dex}"] if pair else []

        if not BACKEND:
            return Result(UNKNOWN, "clean", [], None,
                          "no scanner backend (set WSIG_SRC)", 0.0, liq, sources)

        rpc = _rpc(session, chain)

        # Pool-type gate. The simulator speaks UniswapV2's
        # swap(uint,uint,address,bytes). On a V3/V4/Solidly pool that selector
        # reverts with empty data no matter how healthy the token is, which
        # read as "cannot sell" for every token tried, including USDC.
        # getReserves() is offered only by V2 pairs, so it tells them apart.
        is_v2 = False
        if rpc and pair:
            try:
                res = await rpc("eth_call", [{"to": pair, "data": "0x0902f1ac"}, "latest"])
                is_v2 = bool(res) and res != "0x"
            except Exception:                        # noqa: BLE001
                is_v2 = False

        sim_v, sim_note, sim_tax = None, "", 0.0
        if rpc and pair and is_v2 and chain in honeypot.SUPPORTED:
            try:
                sim_v, sim_note, sim_tax = await PublicSimulator(rpc, chain).can_sell(address, pair)
            except Exception as e:                   # noqa: BLE001
                sim_note = f"simulation error: {str(e)[:70]}"
        elif pair and not is_v2:
            sim_note = f"deepest {chain} pool ({dex}) is not UniswapV2; exit NOT simulated"
        elif not pair:
            sim_note = pair_err or "no pool address found"
        else:
            sim_note = f"{chain} unsupported by the simulator"

        # rpc is deliberately not handed to the scanner: its own simulation
        # path wants the proprietary transfer index these endpoints lack, and
        # the simulation above already covers that ground.
        risk = await safety.scan(session, kind, cid, address,
                                 chain_name=chain, txns=txns, pair=pair)

        if risk.checked:
            sources.append("third-party")
        if sim_v is not None:
            sources.append("own-sim")

        return Result(
            verdict=_decide(risk.level, risk.checked, sim_v),
            level=risk.level, reasons=[_en(r) for r in risk.reasons],
            sim_verdict=sim_v, sim_note=_en(sim_note), sim_tax=sim_tax,
            liquidity=liq, sources=sources,
        )


def check(chain: str, address: str) -> Result:
    return asyncio.run(_run(chain, address))


if __name__ == "__main__":
    print(f"backend: {'found' if BACKEND else 'MISSING'} | endpoints: keyless public\n")
    for chain, addr, label in [
        ("bsc", "0x00eceb9ef38984f937432bb203e54333c9327777", "V2 pool, healthy"),
        ("bsc", "0x02fca66c1d1afb4e2a7884261eb00f63598a7436", "V3 pool, known honeypot"),
        ("base", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "USDC on Base"),
    ]:
        r = check(chain, addr)
        print(f"{label:26} [{chain}] -> {r.verdict}")
        print(f"  sources: {','.join(r.sources) or 'none'}")
        print(f"  {r.summary()[:118]}\n")
