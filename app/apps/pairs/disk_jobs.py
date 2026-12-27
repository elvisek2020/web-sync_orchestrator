"""Přenos na disk: spuštění s kontrolami a fronta párů.

Na disk kopíruje vždy jen jeden pár. Když se kopíruje, další páry jde zařadit do fronty
(`pairs.disk_queued` = čas zařazení); plánovač je spouští jeden po druhém, jakmile se disk uvolní.
Co se zkopíruje, se počítá až při spuštění — výběr se ořízne podle skutečného volného místa
na disku (kapacita v plánu nepočítá soubory, které už na disku leží z předchozího páru).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import replace

from app.common import FLASH_MESSAGES
from app.config import settings
from app.core.plan import Item, PairPlan
from app.core.script import generate_script, script_filename
from app.transfer import disk
from app.transfer.runner import transfer_runner

from . import db as pairs_db
from .state import PairState, load_overview

logger = logging.getLogger("sync.disk")

_start_lock = threading.Lock()      # frontu obsluhuje web i plánovač — nesmí spustit dva páry najednou


def side_desc(pair: dict, side: str) -> str:
    host = pair[f"{side}_host_name"]
    path = pair[f"{side}_path"]
    if host:
        return f"{host}:{path}"
    return f"{settings.local_root}/{path}".rstrip("/")


def script_for(pair: dict, plan: PairPlan) -> str:
    return generate_script(
        pair_name=pair["name"], slug=pair["slug"], plan=plan,
        source_desc=side_desc(pair, "source"), target_desc=side_desc(pair, "target"),
    )


def _fits_free_space(items: list[Item], pair: dict) -> list[Item]:
    """First-fit podle skutečného volného místa (minus rezerva); soubory už na disku se nepočítají."""
    root = disk.pair_dir(pair)
    remaining = disk.disk_info()["free"] - disk.DISK_RESERVE
    selected = []
    for item in items:
        need = disk.bytes_needed([item], root)
        if need <= remaining:
            selected.append(item)
            remaining -= need
    return selected


def _rest_of_batch(items: list[Item], limit: int) -> list[Item]:
    """Zbytek várky přerušené restartem: jen do její původní velikosti."""
    rest = []
    for item in items:
        if item.src.size <= limit:
            rest.append(item)
            limit -= item.src.size
    return rest


def start(st: PairState) -> str:
    """Spustí přenos na disk; vrátí kód hlášky (disk_started = spuštěno)."""
    resume = st.pair["disk_resume"]              # várka přerušená restartem aplikace (zbývající bajty)
    if not st.plan:
        return "no_plan"
    if not st.plan.on_disk:
        return "not_on_disk"
    if st.busy or st.transferring:
        return "transfer_busy"
    wanted = st.plan.selected if resume is None else _rest_of_batch(st.plan.selected, resume)
    # várka se stihla celá, jen se nedopsal skript a .sync-plan → dokončit bez kopírování
    finish_only = resume is not None and not wanted and bool(st.plan.comparison.ondisk)
    if not wanted and not finish_only:
        return "disk_nothing"
    if transfer_runner.disk_running():
        return "disk_busy"
    root = disk.pair_dir(st.pair)
    problem = disk.disk_problem([], root)
    if problem:
        return problem
    items = _fits_free_space(wanted, st.pair)
    if not items and not finish_only:
        return "disk_full"
    pair = st.pair
    started = transfer_runner.start_disk(
        pair, replace(st.plan, selected=items), script_name=script_filename(pair["slug"]),
        make_script=lambda plan: script_for(pair, plan),
    )
    return "disk_started" if started else "disk_busy"


def ready_pairs(overview) -> list[PairState]:
    """Páry, které má „Vše přenést na disk“ zařadit: zahrnuté do přenosu, s něčím v Kopírovat,
    nepřenášejí se a ještě nečekají ve frontě (v pořadí párů)."""
    return [st for st in overview.pairs
            if st.plan and st.plan.on_disk and st.plan.selected and not st.transferring
            and not st.pair["disk_queued"] and not st.pair["direct_queued"]]


def enqueue_all() -> int:
    """Zařadí do fronty všechny připravené páry (v pořadí párů) a hned spustí první. Vrátí počet zařazených."""
    pairs = ready_pairs(load_overview())
    for st in pairs:
        pairs_db.set_disk_queued(st.pair["id"], True)
    if pairs:
        start_next()
    return len(pairs)


def start_next() -> int | None:
    """Spustí další pár z fronty, je-li disk volný. Vrátí id páru, který se spustil.

    Dokud není disk připojený a zapisovatelný, fronta čeká. Pár, který se právě skenuje nebo přenáší, počká.
    Pár, který spustit nejde (nevejde se, není co kopírovat…), z fronty vypadne a do karty Poslední přenos
    na disk se zapíše proč.
    """
    with _start_lock:
        return _start_next()


def _start_next() -> int | None:
    if transfer_runner.disk_running():
        return None
    queue = pairs_db.disk_queue()
    if not queue or disk.clean_problem():
        return None
    overview = load_overview()
    for pair in queue:
        st = overview.get(pair["id"])
        if st and (st.busy or st.transferring):
            continue
        pairs_db.dequeue(pair["id"], "disk")
        code = start(st) if st else "no_plan"
        if code == "disk_started":
            logger.info("Fronta na disk: spuštěn pár %s", pair["name"])
            return pair["id"]
        reason = FLASH_MESSAGES.get(code, ("error", code))[1]
        logger.warning("Fronta na disk: pár %s se nespustil — %s", pair["name"], reason)
        _record_failure(pair["id"], f"Z fronty se nespustil: {reason}")
    return None


def _record_failure(pair_id: int, error: str) -> None:
    tid = pairs_db.create_transfer(pair_id, kind="disk", files_total=0, bytes_total=0, delete_total=0)
    pairs_db.finish_transfer(tid, status="failed", files_done=0, bytes_done=0, deleted=0, failed=0,
                             error=error, log=error)
