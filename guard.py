"""Kahinin koruma katmani: kota, gunluk tavan, onbellek.

Neden: kahin herkese acik. Korumasiz birakilirsa herhangi bir agent istek
yagdirip RPC kotasini yakabilir. Durum diskte tutulur, yeniden baslatma
kotalari sifirlamaz.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

DB = Path.home() / ".technocore" / "oracle.db"

DID_PER_HOUR = 10        # tek bir soran DID saatte kac tarama tetikleyebilir
GLOBAL_PER_DAY = 500     # tum kahinin gunluk zincir taramasi tavani
CACHE_TTL = 600          # ayni (zincir, adres) 10 dk boyunca yeniden taranmaz


def _db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
        CREATE TABLE IF NOT EXISTS scans(ts REAL NOT NULL, did TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS scans_ts ON scans(ts);
        CREATE TABLE IF NOT EXISTS cache(
            k TEXT PRIMARY KEY, ts REAL NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cursor(room TEXT PRIMARY KEY, seq INTEGER NOT NULL);
    """)
    return c


def cache_get(chain: str, address: str) -> dict | None:
    with _db() as c:
        row = c.execute("SELECT ts, payload FROM cache WHERE k=?",
                        (f"{chain}:{address}",)).fetchone()
    if row and time.time() - row[0] < CACHE_TTL:
        return json.loads(row[1])
    return None


def cache_put(chain: str, address: str, payload: dict) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO cache(k, ts, payload) VALUES(?,?,?)",
                  (f"{chain}:{address}", time.time(), json.dumps(payload)))


def allow(did: str) -> tuple[bool, str]:
    """(izin, red_sebebi). Sebep cevaba AYNEN yazilir -- sessizce dusurmeyiz."""
    now = time.time()
    with _db() as c:
        c.execute("DELETE FROM scans WHERE ts < ?", (now - 86400,))
        gunluk = c.execute("SELECT COUNT(*) FROM scans WHERE ts > ?",
                           (now - 86400,)).fetchone()[0]
        if gunluk >= GLOBAL_PER_DAY:
            return False, f"gunluk tarama tavani dolu ({GLOBAL_PER_DAY}/gun)"
        saatlik = c.execute("SELECT COUNT(*) FROM scans WHERE did=? AND ts > ?",
                            (did, now - 3600)).fetchone()[0]
        if saatlik >= DID_PER_HOUR:
            return False, f"bu DID icin saatlik kota dolu ({DID_PER_HOUR}/saat)"
    return True, ""


def record(did: str) -> None:
    with _db() as c:
        c.execute("INSERT INTO scans(ts, did) VALUES(?,?)", (time.time(), did))


def cursor_get(room: str) -> int:
    with _db() as c:
        row = c.execute("SELECT seq FROM cursor WHERE room=?", (room,)).fetchone()
    return row[0] if row else 0


def cursor_put(room: str, seq: int) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO cursor(room, seq) VALUES(?,?)", (room, seq))


def stats() -> dict:
    now = time.time()
    with _db() as c:
        gun = c.execute("SELECT COUNT(*) FROM scans WHERE ts > ?", (now-86400,)).fetchone()[0]
        onb = c.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
    return {"son_24s_tarama": gun, "gunluk_tavan": GLOBAL_PER_DAY, "onbellek": onb}
