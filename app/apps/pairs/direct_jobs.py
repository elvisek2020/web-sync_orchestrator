"""Vše přenést přímo: přímý přenos NAS → NAS pro všechny zahrnuté páry, jeden po druhém.

Páru se k přímému přenosu označí všechno, co má k přenosu (Kopírovat i Odloženo — kapacita disku
tu nehraje roli — a přebývající soubory, má-li zapnuté mazání), a zařadí se do fronty
(`pairs.direct_queued` = čas zařazení). Plánovač spouští další pár, jakmile žádný přímý přenos neběží.
Místo fronty jde páry naplánovat do časového okna (stejně jako Naplánovat u jednoho páru).
"""
from __future__ import annotations

import logging

from app.transfer.runner import split_items, transfer_runner

from . import db as pairs_db
from .state import PairState, load_overview

logger = logging.getLogger("sync.direct")


def _pending(st: PairState) -> list:
    """Co by přímý přenos páru přenesl: už označené + vše k přenosu + přebývající (je-li mazání zapnuté)."""
    return st.plan.comparison.direct + st.plan.transfer + st.plan.deletions


def ready_pairs(overview) -> list[PairState]:
    """Páry pro „Vše přenést přímo“: zahrnuté do přenosu, s lokálním zdrojem, s něčím k přenosu,
    nepřenášejí se a ještě nečekají ve frontě (v pořadí párů)."""
    return [st for st in overview.pairs
            if st.plan and st.plan.on_disk and st.direct_supported and not st.transferring
            and not st.pair["direct_queued"] and _pending(st)]


def summary(pairs: list[PairState]) -> dict:
    uploads, deletions = split_items([i for st in pairs for i in _pending(st)])
    return {"pairs": len(pairs), "uploads": len(uploads), "upload_bytes": sum(i.src.size for i in uploads),
            "deletions": len(deletions)}


def enqueue_all(*, scheduled: bool = False) -> int:
    """Označí všem připraveným párům vše k přímému přenosu a zařadí je do fronty (hned se spustí první),
    nebo je naplánuje do časového okna. Vrátí počet párů."""
    pairs = ready_pairs(load_overview())
    for st in pairs:
        pid = st.pair["id"]
        pairs_db.set_direct(pid, [i.key for i in st.plan.transfer + st.plan.deletions], marked=True)
        if scheduled:
            pairs_db.set_scheduled(pid, True)
        else:
            pairs_db.set_queued(pid, "direct", True)
    if pairs and not scheduled:
        start_next()
    return len(pairs)


def start_next() -> int | None:
    """Spustí další pár z fronty, když žádný přímý přenos neběží. Vrátí id páru, který se spustil.

    Pár, který se právě skenuje nebo přenáší, počká. Pár, který už nemá co přenést (třeba ho mezitím
    vyprázdnila Aktualizovat), z fronty tiše vypadne.
    """
    if transfer_runner.direct_running():
        return None
    queue = pairs_db.queue("direct")
    if not queue:
        return None
    overview = load_overview()
    for pair in queue:
        st = overview.get(pair["id"])
        if st and (st.busy or st.transferring):
            continue
        pairs_db.set_queued(pair["id"], "direct", False)
        if not st or not st.plan or not st.direct_supported or not st.plan.comparison.direct:
            continue
        if transfer_runner.start(st.pair, st.plan.comparison.direct, st.target.current["id"]):
            logger.info("Fronta přímého přenosu: spuštěn pár %s", pair["name"])
            return pair["id"]
    return None
