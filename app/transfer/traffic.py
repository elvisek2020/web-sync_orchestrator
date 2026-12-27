"""Historie přenesených dat pro grafy na Přehledu.

Přenos průběžně (každou minutu a na konci) přičítá do tabulky `traffic` po hodinách, kolik dat
opravdu odeslal a jak dlouho mu to trvalo. Rychlost = bajty / sekundy, takže sedí i u přenosu přes
půlnoc nebo po restartu; přeskočené soubory (už na cíli) ani čekání ve frontě se nepočítají.
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timedelta

from sqlalchemy import text

from app import db

logger = logging.getLogger("sync.traffic")

FLUSH_SECONDS = 60.0
KINDS = ("disk", "direct")
BACKFILL_DONE = "traffic_backfilled"

# období grafů: klíč → (popis, počet sloupců, po hodinách?, popisek každého n-tého sloupce)
RANGES = {
    "24h": ("24 hodin", 24, True, 4),
    "7": ("7 dní", 7, False, 1),
    "30": ("30 dní", 30, False, 5),
    "90": ("90 dní", 90, False, 15),
}
DEFAULT_RANGE = "30"

_UPSERT = (
    "INSERT INTO traffic (hour, pair_id, kind, bytes, seconds, files) VALUES (:h, :p, :k, :b, :s, :f) "
    "ON CONFLICT(hour, pair_id, kind) DO UPDATE SET bytes = bytes + excluded.bytes, "
    "seconds = seconds + excluded.seconds, files = files + excluded.files"
)


class TrafficMeter:
    """Měření jednoho běžícího přenosu; volá se jen z jeho vlákna."""

    def __init__(self, pair_id: int, kind: str) -> None:
        self.pair_id, self.kind = pair_id, kind
        self._since = time.monotonic()
        self._sent = self._files = 0          # co už je zapsané
        self._retry_at = 0.0                  # po chybě zápisu nezkoušet znovu s každým blokem dat

    def update(self, sent: int, files: int, *, force: bool = False) -> None:
        now = time.monotonic()
        new_bytes, new_files = sent - self._sent, files - self._files
        if not new_bytes:
            self._since = now                 # nic se neposílalo (přeskočené soubory) → čas se nepočítá
            if not (force and new_files):
                return
        if not force and (now - self._since < FLUSH_SECONDS or now < self._retry_at):
            return
        try:
            db.execute(_UPSERT, {"h": datetime.now().strftime("%Y-%m-%dT%H"), "p": self.pair_id, "k": self.kind,
                                 "b": new_bytes, "s": now - self._since, "f": new_files})
        except Exception:  # noqa: BLE001 — statistika nesmí shodit přenos; data se zkusí zapsat příště
            logger.exception("Historii přenosu se nepodařilo zapsat")
            self._retry_at = time.monotonic() + FLUSH_SECONDS
            return
        self._since, self._sent, self._files = now, sent, files


def backfill() -> int:
    """Jednou po nasazení: naplní historii z posledních přenosů, které má databáze (výsledky po souborech)."""
    if db.get_setting(BACKFILL_DONE):
        return 0
    rows = []
    for t in db.query_all("SELECT pair_id, kind, results FROM transfers WHERE results IS NOT NULL"):
        try:
            results = json.loads(t["results"] or "[]")
        except ValueError:
            continue
        for r in results:
            if len(r) > 5 and r[2] == "ok" and r[4] and r[5]:
                rows.append({"h": str(r[0])[:13], "p": t["pair_id"], "k": t["kind"],
                             "b": r[4], "s": r[4] / r[5], "f": 1})
    with db.write_tx() as conn:               # vše najednou — při chybě se zkusí celé znovu, nic dvakrát
        if rows:
            conn.execute(text(_UPSERT), rows)
        conn.execute(text("INSERT OR REPLACE INTO settings (key, value) VALUES (:k, '1')"), {"k": BACKFILL_DONE})
    return len(rows)


def has_data() -> bool:
    return db.query_one("SELECT 1 AS x FROM traffic LIMIT 1") is not None


def ticks(top: float) -> list[float]:
    """Hezké hodnoty osy od nuly (3–5 dílků) v desítkových jednotkách: 0, 200 GB, 400 GB…"""
    if top <= 0:
        return [0.0]
    raw = top / 4
    base = 10 ** math.floor(math.log10(raw))
    step = next(m * base for m in (1, 2, 2.5, 5, 10) if m * base >= raw)
    return [step * n for n in range(math.ceil(top / step - 1e-9) + 1)]


def _empty() -> dict:
    return {"bytes": 0, "seconds": 0.0, "files": 0, "speed": None}


def _add(cell: dict, row: dict) -> None:
    for k in ("bytes", "seconds", "files"):
        cell[k] += row[k]
    cell["speed"] = cell["bytes"] / cell["seconds"] if cell["seconds"] else None


_DAYS = ("po", "út", "st", "čt", "pá", "so", "ne")


def chart(range_key: str, now: datetime | None = None) -> dict:
    """Data grafů za období: sloupce (dny nebo hodiny), součty podle druhu a osy."""
    key = range_key if range_key in RANGES else DEFAULT_RANGE
    _, count, hourly, every = RANGES[key]
    now = now or datetime.now()
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    width = 13 if hourly else 10                          # délka předpony času = sloupec
    slots, index = [], {}
    for n in range(count):
        at = now - step * (count - 1 - n)
        if hourly:
            label, title = f"{at.hour}:00", f"{at.day}. {at.month}. {at.hour}:00–{(at.hour + 1) % 24}:00"
        else:
            title = f"{_DAYS[at.weekday()]} {at.day}. {at.month}."
            label = f"{_DAYS[at.weekday()]} {at.day}." if count <= 7 else f"{at.day}. {at.month}."
        nth, off = divmod(count - 1 - n, every)           # popisky se počítají od posledního sloupce
        slot = {"label": "" if off else label, "minor": bool(every > 1 and nth % 2), "title": title,
                **{k: _empty() for k in KINDS}}
        slots.append(slot)
        index[at.isoformat()[:width]] = slot
    totals = {k: _empty() for k in KINDS}
    first = (now - step * (count - 1)).isoformat()[:width]
    for row in db.query_all(
        f"SELECT substr(hour, 1, {width}) AS slot, kind, SUM(bytes) AS bytes, SUM(seconds) AS seconds, "
        "SUM(files) AS files FROM traffic WHERE hour >= :first GROUP BY slot, kind", {"first": first},
    ):
        if row["slot"] in index and row["kind"] in KINDS:
            _add(index[row["slot"]][row["kind"]], row)
            _add(totals[row["kind"]], row)
    size_ticks = ticks(max(sum(s[k]["bytes"] for k in KINDS) for s in slots))
    speed_ticks = ticks(max(s[k]["speed"] or 0 for s in slots for k in KINDS))
    return {
        "range": key, "ranges": {k: v[0] for k, v in RANGES.items()}, "slots": slots, "totals": totals,
        "dense": every > 1, "empty": not any(totals[k]["bytes"] for k in KINDS), "hourly": hourly,
        "size_ticks": size_ticks, "speed_ticks": speed_ticks,
        "lines": {k: _segments(slots, k, speed_ticks[-1]) for k in KINDS},
    }


def _segments(slots: list[dict], kind: str, top: float) -> list[str]:
    """Spojnice rychlosti jen mezi sousedními sloupci s daty (přes prázdné dny se čára nevede)."""
    out, run = [], []
    for n, slot in enumerate(slots + [None]):
        speed = slot[kind]["speed"] if slot else None
        if speed:
            run.append(f"{(n + 0.5) / len(slots) * 100:.3f},{100 - speed / top * 100:.3f}")
            continue
        if len(run) > 1:
            out.append(" ".join(run))
        run = []
    return out
