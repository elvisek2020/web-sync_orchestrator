"""Přehled — páry, stav skenů, co je k přenosu, kapacita disku."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from app.transfer.window import get_refresh_time, get_window, refresh_label
from app.apps.pairs import db as pairs_db
from app.apps.pairs import direct_jobs, disk_jobs
from app.apps.pairs.state import load_overview
from app.common import page_ctx, redirect, safe_next
from app.scan.runner import runner
from app.transfer import disk, traffic
from app.transfer.runner import transfer_runner
from app.transfer.scheduler import scheduler
from app.templates_engine import templates

router = APIRouter(tags=["overview"])

CHART_COOKIE = "graf_obdobi"


def _render(request: Request):
    ov = load_overview()
    partial = bool(request.headers.get("HX-Request"))
    template = "overview/_table.html" if partial else "overview/index.html"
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
        direct_ready={st.pair["id"]: direct_jobs.summary([st]) for st in ov.pairs if direct_jobs.is_ready(st)},
        direct_running=transfer_runner.direct_running(),
        disk_waiting=bool(disk.clean_problem()),
        direct_retry={p["id"]: p["direct_queued"] for p in pairs_db.queue("direct")
                      if p["direct_queued"] > datetime.now().isoformat()},
        problems={st.pair["id"]: pairs_db.last_problem(st.pair["id"]) for st in ov.pairs if not st.transferring},
        chart=traffic.chart(request.cookies.get(CHART_COOKIE, "")) if not partial and traffic.has_data() else None,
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
    if not transfer_runner.disk_running() and not pairs_db.disk_queue():
        return redirect("/", "disk_all_failed")     # nic se nespustilo — důvod je u jednotlivých párů
    return redirect("/", "disk_all_queued")


@router.post("/prenest-vse-primo")
def direct_all(naplanovat: str = ""):
    """Vše přenést přímo: všechny zahrnuté páry s lokálním zdrojem přímo na NAS2, jeden po druhém
    (s ?naplanovat=1 jen v časovém okně)."""
    scheduled = bool(naplanovat)
    if scheduled and get_window() is None:
        return redirect("/", "schedule_no_window")
    if not direct_jobs.enqueue(direct_jobs.ready_pairs(load_overview()), scheduled=scheduled):
        return redirect("/", "direct_all_nothing")
    if scheduled:
        scheduler.wake()                        # je-li okno právě otevřené, začne hned
        return redirect("/", "direct_all_scheduled")
    return redirect("/", "direct_all_queued")


@router.post("/pary/{pair_id:int}/prenest-primo")
def direct_pair(pair_id: int, naplanovat: str = ""):
    """Přímý přenos celého páru z Přehledu: vše k přenosu rovnou na NAS2 (hned / ve frontě / v okně)."""
    st = load_overview().get(pair_id)
    if not st or not st.plan:
        return redirect("/", "no_plan")
    if not st.direct_supported:
        return redirect("/", "direct_local_only")
    if not direct_jobs.is_ready(st):
        return redirect("/", "direct_not_ready")
    if naplanovat:
        if get_window() is None:
            return redirect("/", "schedule_no_window")
        direct_jobs.enqueue([st], scheduled=True)
        scheduler.wake()
        return redirect("/", "direct_scheduled")
    direct_jobs.enqueue([st])
    waiting = (pairs_db.get_pair(pair_id) or {}).get("direct_queued")
    return redirect("/", "direct_queued" if waiting else "direct_started")


@router.get("/grafy", response_class=HTMLResponse)
def charts(request: Request, obdobi: str = ""):
    """Grafy za zvolené období (HTMX); volba se pamatuje v cookie."""
    if not request.headers.get("HX-Request"):
        return redirect("/")
    chart = traffic.chart(obdobi or request.cookies.get(CHART_COOKIE, ""))
    response = templates.TemplateResponse(request, "overview/_charts.html", {
        "request": request, "chart": chart})
    if obdobi:
        response.set_cookie(CHART_COOKIE, chart["range"], max_age=365 * 86400, samesite="lax", httponly=True)
    return response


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


