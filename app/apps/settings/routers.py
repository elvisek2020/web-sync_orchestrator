"""Nastavení — páry, SSH hosté, kapacita disku, výchozí vzory."""
from __future__ import annotations

import json
import logging
import os
import posixpath
import stat

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from app import db
from app.apps.pairs import db as pairs_db
from app.apps.pairs.state import get_capacity, load_overview
from app.common import page_ctx, redirect
from app.config import settings
from app.core.excludes import DEFAULT_EXCLUDE_PATTERNS, parse_patterns
from app.scan.common import ScanError, cz_items
from app.scan.runner import runner
from app.scan.sftp import SftpSession, test_connection
from app.templates_engine import templates
from app.transfer import disk
from app.transfer.disk import disk_info, usable_capacity  # noqa: F401 — usable_capacity i pro testy
from app.transfer.runner import SPEED_AFTER_CHOICES, speed_limit, transfer_runner
from app.transfer.scheduler import scheduler
from app.transfer.window import (
    get_refresh_time, get_window, parse, parse_time, refresh_label, set_refresh_time, set_window,
)

from . import db as settings_db

logger = logging.getLogger("sync.settings")
router = APIRouter(tags=["settings"])


def _default_excludes_text() -> str:
    return db.get_setting("default_excludes", "\n".join(DEFAULT_EXCLUDE_PATTERNS))


@router.get("/nastaveni", response_class=HTMLResponse)
def settings_page(request: Request):
    entries = disk.all_entries()
    capacity = get_capacity()
    return templates.TemplateResponse(request, "settings/index.html", page_ctx(
        request, current_tab="settings",
        pairs=pairs_db.list_pairs(), hosts=settings_db.list_hosts(),
        capacity_gb=f"{capacity / 1e9:g}".replace(".", ",") if capacity else "",
        default_excludes=_default_excludes_text(), local_root=str(settings.local_root),
        disk=disk_info(), disk_data=disk.entries_summary(entries), refresh_pairs=_pairs_to_refresh(),
        window=get_window(),
        refresh_time=refresh_label(get_refresh_time()),
        csv_export=csv_export_enabled(), speed_after_choices=SPEED_AFTER_CHOICES, **_speed_ctx(),
    ))


def _speed_ctx() -> dict:
    limit, after = speed_limit()
    mb = f"{limit / 1e6:g}".replace(".", ",") if limit else ""
    return {"min_speed": mb, "min_speed_after": int(after // 60) or 3}


def csv_export_enabled() -> bool:
    return db.get_setting("csv_export", "0") == "1"


def _pairs_to_refresh() -> list[dict]:
    """Páry, které mají něco k přenosu (Kopírovat, Odloženo) nebo na disku — jen u nich se po to-nas
    plán změní. Páry bez toho se znovu neskenují."""
    return [st.pair for st in load_overview().pairs
            if st.plan and (st.plan.transfer or st.plan.comparison.ondisk)]


# --- disk a vzory ---

@router.post("/nastaveni/disk/nacist")
def read_disk_capacity():
    info = disk_info()
    if not info["mounted"]:
        return redirect("/nastaveni", "disk_missing")
    # S rezervou — skript před kopírováním ještě sám ověří skutečné volné místo.
    db.set_setting("disk_capacity", str(info["usable"]))
    return redirect("/nastaveni", "disk_read")


@router.post("/nastaveni/disk/vycistit")
def clean_disk(aktualizovat: str = ""):
    """Smaže celý obsah disku — příprava na další kolo.
    S ?aktualizovat=1 pak přeskenuje páry, které mají něco k přenosu (po to-nas, ať jejich plán
    neobsahuje přenesené soubory); páry s nulou k přenosu se neskenují."""
    if transfer_runner.disk_running():
        return redirect("/nastaveni", "disk_clean_busy")
    problem = disk.clean_problem()
    if problem:
        return redirect("/nastaveni", problem)
    entries = disk.all_entries()
    if not entries:
        return redirect("/nastaveni", "disk_clean_empty")
    refresh = _pairs_to_refresh() if aktualizovat else []
    failed = disk.clean(entries)
    if failed:
        logger.error("Vyčištění disku: nepodařilo se smazat %s", ", ".join(failed))
        return redirect("/nastaveni", "disk_clean_failed")
    logger.info("Disk vyčištěn: %s", ", ".join(e.name for e in entries))
    if refresh:
        for pair in refresh:
            runner.start_pair(pair["id"])
        return redirect("/", "disk_cleaned_refresh")
    return redirect("/nastaveni", "disk_cleaned")


@router.post("/nastaveni/volby")
def save_options(request: Request, csv_export: str = Form(""), min_speed: str = Form(""),
                 min_speed_after: str = Form("3")):
    """Další volby se ukládají hned při změně (HTMX) — bez tlačítka."""
    value = min_speed.strip().replace(" ", "").replace(",", ".")
    try:
        limit = int(float(value) * 1e6) if value else 0
        after = int(min_speed_after)
    except ValueError:
        limit, after = -1, 0
    if limit < 0 or after not in SPEED_AFTER_CHOICES:
        if request.headers.get("HX-Request"):
            return Response(status_code=204, headers={"HX-Trigger": json.dumps(
                {"notify": {"message": "Neplatná rychlost — zadej číslo v MB/s, např. 1 nebo 0,5.", "type": "error"}})})
        return redirect("/nastaveni", "speed_invalid")
    db.set_setting("csv_export", "1" if csv_export else "0")
    db.set_setting("direct_min_speed", str(limit))
    db.set_setting("direct_min_speed_after", str(after))
    if request.headers.get("HX-Request"):
        return Response(status_code=204, headers={
            "HX-Trigger": json.dumps({"notify": {"message": "Uloženo.", "type": "success"}})})
    return redirect("/nastaveni", "saved")


@router.post("/nastaveni/planovani")
def save_planning(refresh_time: str = Form(""), window_from: str = Form(""), window_to: str = Form("")):
    """Automatická aktualizace a okno pro naplánovaný přenos — uloží se obojí, nebo nic."""
    if (refresh_time or "").strip() and parse_time(refresh_time) is None:
        return redirect("/nastaveni", "refresh_invalid")
    if ((window_from or "").strip() or (window_to or "").strip()) and parse(f"{window_from}-{window_to}") is None:
        return redirect("/nastaveni", "window_invalid")
    set_refresh_time(refresh_time)
    set_window(window_from, window_to)
    scheduler.wake()
    return redirect("/nastaveni", "saved")


@router.post("/nastaveni/disk")
def save_capacity(capacity_gb: str = Form("")):
    value = capacity_gb.strip().replace(" ", "").replace(",", ".")
    try:
        gb = float(value) if value else 0.0
    except ValueError:
        gb = 0.0
    db.set_setting("disk_capacity", str(int(max(gb, 0) * 1e9)))
    return redirect("/nastaveni", "saved")


@router.post("/nastaveni/vzory")
def save_excludes(default_excludes: str = Form(""), reset: str = Form("")):
    text = "\n".join(DEFAULT_EXCLUDE_PATTERNS) if reset else "\n".join(parse_patterns(default_excludes))
    db.set_setting("default_excludes", text)
    return redirect("/nastaveni", "saved")


# --- páry ---

def _clean_local_path(path: str) -> str | None:
    """Relativní cesta pod LOCAL_ROOT; None, když by vedla ven."""
    rel = posixpath.normpath("/" + path.strip()).lstrip("/")
    if rel in ("", "."):
        return ""
    if rel.startswith(".."):
        return None
    return rel


def _clean_remote_path(path: str) -> str:
    # normpath by „//share“ nechal se dvěma lomítky (POSIX) — proto nejdřív lstrip
    return posixpath.normpath("/" + path.strip().lstrip("/"))


def _pair_form_ctx(request: Request, pair: dict | None, form: dict, error: str | None = None):
    return templates.TemplateResponse(request, "settings/pair_form.html", page_ctx(
        request, current_tab="settings", pair=pair, form=form, error=error,
        hosts=settings_db.list_hosts(), local_root=str(settings.local_root),
    ), status_code=400 if error else 200)


@router.get("/nastaveni/pary/novy", response_class=HTMLResponse)
def new_pair(request: Request):
    hosts = settings_db.list_hosts()
    form = {"name": "", "source_host_id": "", "source_path": "", "target_host_id": str(hosts[0]["id"]) if hosts else "", "target_path": ""}
    return _pair_form_ctx(request, None, form)


@router.get("/nastaveni/pary/{pair_id:int}", response_class=HTMLResponse)
def edit_pair(request: Request, pair_id: int):
    pair = pairs_db.get_pair(pair_id)
    if not pair:
        return redirect("/nastaveni")
    form = {k: ("" if pair[k] is None else str(pair[k])) for k in
            ("name", "source_host_id", "source_path", "target_host_id", "target_path")}
    return _pair_form_ctx(request, pair, form)


def _parse_pair_form(form: dict) -> tuple[dict | None, str | None]:
    name = form["name"].strip()
    if not name:
        return None, "Vyplňte název páru."
    data = {"name": name}
    for side, label in (("source", "zdroje"), ("target", "cíle")):
        host_id = int(form[f"{side}_host_id"]) if form[f"{side}_host_id"] else None
        if host_id and not settings_db.get_host_public(host_id):
            return None, f"Neznámý SSH host {label}."
        raw = form[f"{side}_path"]
        if not raw.strip():
            return None, f"Vyplňte cestu {label}."
        path = _clean_remote_path(raw) if host_id else _clean_local_path(raw)
        if path is None:
            return None, f"Cesta {label} musí být uvnitř {settings.local_root}."
        data[f"{side}_host_id"] = host_id
        data[f"{side}_path"] = path
    return data, None


def _pair_active(pair_id: int) -> bool:
    return runner.pair_running(pair_id) or transfer_runner.active(pair_id) is not None


@router.post("/nastaveni/pary")
@router.post("/nastaveni/pary/{pair_id:int}")
def save_pair(
    request: Request,
    pair_id: int | None = None,
    name: str = Form(""),
    source_host_id: str = Form(""),
    source_path: str = Form(""),
    target_host_id: str = Form(""),
    target_path: str = Form(""),
):
    form = {"name": name, "source_host_id": source_host_id, "source_path": source_path,
            "target_host_id": target_host_id, "target_path": target_path}
    pair = pairs_db.get_pair(pair_id) if pair_id else None
    data, error = _parse_pair_form(form)
    if not error:
        clash = db.query_one("SELECT id FROM pairs WHERE name = :n AND id <> :id", {"n": data["name"], "id": pair_id or 0})
        if clash:
            error = "Pár s tímto názvem už existuje."
    if not error and pair and any(pair[k] != v for k, v in data.items()) and _pair_active(pair_id):
        error = "U páru právě běží sken nebo přenos — počkej na dokončení, nebo ho nejdřív zruš."
    if error:
        return _pair_form_ctx(request, pair, form, error)
    pairs_db.save_pair(pair_id, data)
    return redirect("/nastaveni", "saved")


@router.post("/nastaveni/pary/{pair_id:int}/smazat")
def delete_pair(pair_id: int):
    if _pair_active(pair_id):
        return redirect("/nastaveni", "pair_active")
    pairs_db.delete_pair(pair_id)
    return redirect("/nastaveni", "deleted")


@router.post("/nastaveni/pary/{pair_id:int}/posunout")
def move_pair(pair_id: int, direction: int = Form(0)):
    pairs_db.move_pair(pair_id, -1 if direction < 0 else 1)
    return redirect("/nastaveni")


def _test_side(host_id: str, path: str) -> tuple[bool, str]:
    if not path.strip():
        return False, "Cesta není vyplněná."
    if host_id:
        host = settings_db.get_host_secret(int(host_id))
        if not host:
            return False, "Neznámý host."
        try:
            return True, test_connection(host, _clean_remote_path(path))
        except ScanError as e:
            return False, str(e)
        except Exception as e:
            return False, f"Chyba: {e}"
    rel = _clean_local_path(path)
    if rel is None:
        return False, f"Cesta musí být uvnitř {settings.local_root}."
    full = settings.local_root / rel
    if not full.is_dir():
        return False, f"Složka {full} neexistuje."
    try:
        count = len(os.listdir(full))
    except OSError as e:
        return False, f"Složku {full} nelze přečíst: {e}"
    return True, f"Složka {full} existuje ({cz_items(count)})."


BROWSE_LIMIT = 500


def _visible_dir(name: str) -> bool:
    # systémové složky NASu (@appstore, #recycle, .snapshot…) v prohlížeči nenabízet
    return not name.startswith((".", "@", "#"))


def _browse_local(path: str) -> dict:
    rel = _clean_local_path(path or "") or ""
    full = settings.local_root / rel
    while rel and not full.is_dir():  # neexistující cesta → nejbližší existující nadřazená
        rel = posixpath.dirname(rel)
        full = settings.local_root / rel
    result = {"display": str(full), "value": rel, "parent": posixpath.dirname(rel) if rel else None, "children": [], "error": None}
    try:
        with os.scandir(full) as it:
            names = [e.name for e in it if e.is_dir(follow_symlinks=False) and _visible_dir(e.name)]
    except OSError as e:
        result["error"] = f"Složku nelze přečíst: {e}"
        return result
    for name in sorted(names, key=str.casefold)[:BROWSE_LIMIT]:
        result["children"].append((name, f"{rel}/{name}" if rel else name))
    return result


def _browse_remote(host_id: int, path: str) -> dict:
    root = _clean_remote_path(path or "/")
    result = {"display": root, "value": root, "parent": posixpath.dirname(root) if root != "/" else None, "children": [], "error": None}
    host = settings_db.get_host_secret(host_id)
    if not host:
        result["error"] = "Neznámý SSH host."
        return result
    session = SftpSession(host["host"], int(host["port"]), host["username"], host["password"])
    try:
        session.connect()
        try:
            attrs = session.listdir_attr(root)
        except FileNotFoundError:
            result["error"] = f"Složka {root} neexistuje."
            return result
        names = [a.filename for a in attrs if stat.S_ISDIR(a.st_mode or 0) and _visible_dir(a.filename)]
        for name in sorted(names, key=str.casefold)[:BROWSE_LIMIT]:
            result["children"].append((name, posixpath.join(root, name)))
    except ScanError as e:
        result["error"] = str(e)
    except Exception as e:
        result["error"] = f"Chyba: {e}"
    finally:
        session.close()
    return result


@router.get("/nastaveni/prochazet", response_class=HTMLResponse)
def browse_folders(request: Request, side: str = "source", host_id: str | None = None, path: str | None = None):
    side = side if side in ("source", "target") else "source"
    # První otevření posílá hodnoty z formuláře (source_host_id, source_path…), další kroky host_id a path.
    if host_id is None:
        host_id = request.query_params.get(f"{side}_host_id", "")
    if path is None:
        path = request.query_params.get(f"{side}_path", "")
    listing = _browse_remote(int(host_id), path) if host_id else _browse_local(path)
    return templates.TemplateResponse(request, "settings/_browser.html", {
        "request": request, "side": side, "host_id": host_id, **listing,
    })


@router.post("/nastaveni/pary/test", response_class=HTMLResponse)
def test_pair_paths(
    request: Request,
    source_host_id: str = Form(""), source_path: str = Form(""),
    target_host_id: str = Form(""), target_path: str = Form(""),
):
    results = [
        ("Zdroj", *_test_side(source_host_id, source_path)),
        ("Cíl", *_test_side(target_host_id, target_path)),
    ]
    return templates.TemplateResponse(request, "settings/_test_result.html", {"request": request, "results": results})


# --- SSH hosté ---

def _host_form_ctx(request: Request, host: dict | None, form: dict, error: str | None = None):
    return templates.TemplateResponse(request, "settings/host_form.html", page_ctx(
        request, current_tab="settings", host=host, form=form, error=error,
    ), status_code=400 if error else 200)


@router.get("/nastaveni/hosty/novy", response_class=HTMLResponse)
def new_host(request: Request):
    return _host_form_ctx(request, None, {"name": "", "host": "", "port": "22", "username": ""})


@router.get("/nastaveni/hosty/{host_id:int}", response_class=HTMLResponse)
def edit_host(request: Request, host_id: int):
    host = settings_db.get_host_public(host_id)
    if not host:
        return redirect("/nastaveni")
    form = {k: str(host[k]) for k in ("name", "host", "port", "username")}
    return _host_form_ctx(request, host, form)


def _parse_host_form(name: str, host: str, port: str, username: str) -> tuple[dict | None, str | None]:
    if not name.strip() or not host.strip() or not username.strip():
        return None, "Vyplňte název, adresu a uživatele."
    try:
        port_num = int(port or 22)
        if not 0 < port_num < 65536:
            raise ValueError
    except ValueError:
        return None, "Port musí být číslo 1–65535."
    return {"name": name.strip(), "host": host.strip(), "port": port_num, "username": username.strip()}, None


@router.post("/nastaveni/hosty")
@router.post("/nastaveni/hosty/{host_id:int}")
def save_host(
    request: Request,
    host_id: int | None = None,
    name: str = Form(""), host: str = Form(""), port: str = Form("22"), username: str = Form(""),
    password: str = Form(""), keep_password: str = Form(""),
):
    existing = settings_db.get_host_public(host_id) if host_id else None
    form = {"name": name, "host": host, "port": port, "username": username}
    data, error = _parse_host_form(name, host, port, username)
    if not error:
        clash = db.query_one("SELECT id FROM hosts WHERE name = :n AND id <> :id", {"n": data["name"], "id": host_id or 0})
        if clash:
            error = "Host s tímto názvem už existuje."
    moved = bool(not error and existing and (existing["host"], existing["port"]) != (data["host"], data["port"]))
    if moved and any(_pair_active(p["id"]) for p in pairs_db.pairs_of_host(host_id)):
        error = "U páru na tomto hostu právě běží sken nebo přenos — počkej na dokončení, nebo ho nejdřív zruš."
    if error:
        return _host_form_ctx(request, existing, form, error)
    new_password = None if (existing and keep_password and not password) else password
    settings_db.save_host(host_id, password=new_password, **data)
    if moved:
        pairs_db.forget_host_scans(host_id)
    return redirect("/nastaveni", "saved")


@router.post("/nastaveni/hosty/{host_id:int}/smazat")
def delete_host(host_id: int):
    if settings_db.host_in_use(host_id):
        return redirect("/nastaveni", "host_in_use")
    settings_db.delete_host(host_id)
    return redirect("/nastaveni", "deleted")


@router.post("/nastaveni/hosty-test", response_class=HTMLResponse)
def test_host(
    request: Request,
    host_id: str = Form(""), host: str = Form(""), port: str = Form("22"), username: str = Form(""),
    password: str = Form(""),
):
    data, error = _parse_host_form("test", host, port, username)
    results = []
    if error:
        results.append(("Spojení", False, error))
    else:
        stored = settings_db.get_host_secret(int(host_id)) if not password and host_id.isdigit() else None
        if stored and stored["password"]:
            # Uložené heslo smí jen tam, kam patří — jinak by ho test poslal na jakoukoli zadanou adresu.
            if any(stored[k] != data[k] for k in ("host", "port", "username")):
                results.append(("Spojení", False, "Adresa, port nebo uživatel se liší od uloženého hosta — "
                                                  "pro test zadej heslo znovu."))
                return templates.TemplateResponse(request, "settings/_test_result.html",
                                                  {"request": request, "results": results})
            password = stored["password"]
        try:
            results.append(("Spojení", True, test_connection(dict(data, password=password))))
        except ScanError as e:
            results.append(("Spojení", False, str(e)))
        except Exception as e:
            results.append(("Spojení", False, f"Chyba: {e}"))
    return templates.TemplateResponse(request, "settings/_test_result.html", {"request": request, "results": results})
