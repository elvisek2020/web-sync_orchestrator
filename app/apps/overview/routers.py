"""Přehled — páry, stav skenů, co je k přenosu, kapacita disku."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from app.transfer.window import get_refresh_time, get_window, refresh_label
from app.apps.pairs import db as pairs_db
from app.apps.pairs import direct_jobs, disk_jobs
from app.apps.pairs.state import load_overview
from app.common import page_ctx, redirect, safe_next
from app.scan.runner import runner
from app.transfer import disk
from app.transfer.runner import transfer_runner
from app.transfer.scheduler import scheduler
from app.templates_engine import templates

router = APIRouter(tags=["overview"])


def _render(request: Request):
    ov = load_overview()
    template = "overview/_table.html" if request.headers.get("HX-Request") else "overview/index.html"
    running = transfer_runner.disk_running()
    ready = disk_jobs.ready_pairs(ov)
    return templates.TemplateResponse(request, template, page_ctx(
        request, current_tab="overview", ov=ov, window=get_window(),
        refresh_time=refresh_label(get_refresh_time()),
        disk_queue={p["id"]: n for n, p in enumerate(pairs_db.disk_queue(), 1)},
        disk_available=disk.disk_info()["mounted"],
        disk_running_id=running.pair_id if running else None,
        disk_all={"pairs": len(ready), "files": sum(len(st.plan.selected) for st in ready),
                  "bytes": sum(i.src.size for st in ready for i in st.plan.selected)},
        direct_queue={p["id"]: n for n, p in enumerate(pairs_db.queue("direct"), 1)},
        direct_available=any(st.direct_supported for st in ov.pairs),
        direct_all=direct_jobs.summary(direct_jobs.ready_pairs(ov)),
    ))


@router.get("/", response_class=HTMLResponse)
def overview_page(request: Request):
    return _render(request)


@router.post("/aktualizovat-vse")
def refresh_all():
    for pair in pairs_db.list_pairs():
        runner.start_pair(pair["id"])
    return redirect("/", "scan_all_started")


@router.post("/prenest-vse-na-disk")
def disk_all():
    """Vše přenést na disk: všechny zahrnuté páry s něčím v Kopírovat do fronty, jeden po druhém."""
    problem = disk.clean_problem()                  # disk připojený, zapisovatelný, čitelný…
    if problem:
        return redirect("/", problem)
    if not disk_jobs.enqueue_all():
        return redirect("/", "disk_all_nothing")
    return redirect("/", "disk_all_queued")


@router.post("/prenest-vse-primo")
def direct_all(naplanovat: str = ""):
    """Vše přenést přímo: všechny zahrnuté páry s lokálním zdrojem přímo na NAS2, jeden po druhém
    (s ?naplanovat=1 jen v časovém okně)."""
    scheduled = bool(naplanovat)
    if scheduled and get_window() is None:
        return redirect("/", "schedule_no_window")
    if not direct_jobs.enqueue_all(scheduled=scheduled):
        return redirect("/", "direct_all_nothing")
    if scheduled:
        scheduler.wake()                        # je-li okno právě otevřené, začne hned
        return redirect("/", "direct_all_scheduled")
    return redirect("/", "direct_all_queued")


@router.post("/pary/{pair_id:int}/aktualizovat")
def refresh_pair(pair_id: int, next: str = Form("/")):
    if transfer_runner.active(pair_id):
        return redirect(safe_next(next), "transfer_running")
    started = runner.start_pair(pair_id)
    return redirect(safe_next(next), "scan_started" if started else "scan_running")


@router.post("/pary/{pair_id:int}/aktualizovat/{side}")
def refresh_side(pair_id: int, side: str, next: str = Form("/")):
    started = runner.start(pair_id, side) if side in ("source", "target") else None
    return redirect(safe_next(next), "scan_started" if started else "scan_running")


@router.post("/pary/{pair_id:int}/zrusit")
def cancel_pair(pair_id: int, next: str = Form("/")):
    runner.cancel_pair(pair_id)
    return redirect(safe_next(next), "scan_cancelled")


@router.post("/skeny/{scan_id:int}/zrusit")
def cancel_scan(scan_id: int, next: str = Form("/")):
    runner.cancel(scan_id)
    return redirect(safe_next(next), "scan_cancelled")


