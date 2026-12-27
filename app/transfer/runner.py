"""Přenosy na pozadí: přímý přenos NAS → NAS (nahrání označených souborů a smazání označených
přebývajících) a přenos na disk (plán páru do <disk>/<slug>/ místo kroku to-disk skriptu).

Zásady:
- běží na pozadí ve vlákně; průběh je v paměti (UI se ptá každou sekundu);
- soubor se nahrává pod dočasným názvem (.jmeno.syncpart) a přejmenuje se až celý —
  na cíli nikdy nezůstane napůl nahraný soubor; přerušené nahrávání příště naváže;
- chyba jednoho souboru přenos nezastaví; při výpadku spojení se čeká a pak naváže;
- průběh se každou minutu ukládá do DB, po restartu aplikace přenos sám pokračuje;
- soubor, který už na cíli celý je (navázání po přerušení), se přeskočí;
- přímý přenos promítne výsledek do posledního skenu cíle, takže čísla u páru sedí hned;
  přenos na disk uloží na disk i skript a po úplném dokončení manifest .sync-plan.
"""
from __future__ import annotations

import logging
import os
import posixpath
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app import db
from app.config import settings
from app.core.keys import FileRec
from app.core.plan import EXTRA, Item
from app.scan.common import AuthError

from . import disk
from .targets import LocalTarget, SftpTarget, as_str, part_name
from .traffic import TrafficMeter
from .window import Window

logger = logging.getLogger("sync.transfer")

CHUNK = 256 * 1024
FILE_RETRIES = 3
RESUME_CHECK = 1024 * 1024    # tolik posledních bajtů rozpracovaného souboru se před navázáním porovná se zdrojem
SPEED_WINDOW = 20.0           # sekund pro klouzavý průměr rychlosti
SPEED_SAMPLE = 0.25           # sekund mezi vzorky rychlosti
RECONNECT_FOR = 30 * 60.0     # sekund: tak dlouho se čeká na obnovení spojení s NAS2
RECONNECT_PAUSES = (5, 10, 20, 40, 60)   # sekund mezi pokusy (poslední se opakuje)
RECONNECT_FUTILE = 5          # výpadků po sobě, při kterých se soubor neposunul dál → chyba souboru
RETRY_QUEUED = timedelta(minutes=15)     # pár z fronty, když je NAS2 nedostupný: další pokus
CHECKPOINT = 60.0             # sekund mezi uložením průběhu do DB
MAX_FAILURES_IN_ROW = 5       # pak se přenos ukončí (nejspíš je cíl nedostupný)
SLOW_WINDOW = 60.0            # sekund: průměr rychlosti pro hlídání minimální rychlosti
SLOW_MIN_SPAN = 10.0          # sekund dat nejméně, než se průměr hodnotí


class TransferCancelled(Exception):
    pass


class WindowClosed(Exception):
    """Naplánovaný přenos: okno skončilo — rozpracovaný soubor se dokončil, další už nezačne."""


class TooSlow(Exception):
    """Průměrná rychlost byla pod limitem — rozpracovaný soubor se dokončil, další už nezačne."""


class ConnectionLost(Exception):
    """Spojení s cílem se nepodařilo obnovit."""


class SourceChanged(OSError):
    """Zdrojový soubor se během kopírování změnil — kopie by byla slepená ze dvou verzí."""


@dataclass
class TransferProgress:
    files_total: int = 0
    bytes_total: int = 0
    delete_total: int = 0
    files_done: int = 0
    bytes_done: int = 0
    deleted: int = 0
    failed: int = 0
    skipped: int = 0              # už byly na cíli celé (navázání)
    current: str = ""
    current_no: int = 0           # pořadí právě zpracovávané položky (1…) v aktuální fázi
    current_size: int = 0
    current_done: int = 0
    phase: str = "Připojuji se…"
    started: float = field(default_factory=time.monotonic)
    cancel: threading.Event = field(default_factory=threading.Event)
    samples: deque = field(default_factory=lambda: deque(maxlen=200))
    resumed_from: int = 0         # odkud se u aktuálního souboru naposledy navázalo
    sent: int = 0                 # bajty opravdu odeslané (bez skoků navázání/přeskočení) — pro limit rychlosti
    slow_samples: deque = field(default_factory=deque)   # (čas, sent) za posledních SLOW_WINDOW s
    slow: tuple | None = None     # (průměrná rychlost, limit) — pod limitem, po souboru se zastaví
    log_lines: deque = field(default_factory=lambda: deque(maxlen=2000))
    errors: list = field(default_factory=list)
    results: list = field(default_factory=list)   # po souborech: [čas ISO, cesta, stav, podrobnost, velikost, B/s]

    def log(self, message: str) -> None:
        now = datetime.now()
        self.log_lines.append(f"{now.day}. {now.month}. {now:%H:%M:%S} {message}")

    def result(self, path: str, status: str, detail: str = "", size: int | None = None,
               speed: float | None = None) -> None:
        """Jak dopadl soubor: ok | skipped (už na cíli) | deleted | gone (už neexistoval) | error.
        speed = průměrná rychlost přenosu souboru (jen odeslaná data), u ostatních stavů None."""
        self.results.append([datetime.now().isoformat(timespec="seconds"), path, status, detail, size,
                             round(speed) if speed else None])

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise TransferCancelled("Přenos byl zrušen.")

    def add_bytes(self, n: int) -> None:
        self.bytes_done += n
        self.current_done += n
        self.sent += n
        now = time.monotonic()
        if not self.samples or now - self.samples[-1][0] >= SPEED_SAMPLE:
            self.samples.append((now, self.bytes_done))
        if not self.slow_samples or now - self.slow_samples[-1][0] >= SPEED_SAMPLE:
            self.slow_samples.append((now, self.sent))
        while self.slow_samples and now - self.slow_samples[0][0] > SLOW_WINDOW:
            self.slow_samples.popleft()

    def reset_speed(self) -> None:
        """Skok v počtu bajtů (navázání, přeskočený soubor) nemá zkreslit zobrazenou rychlost."""
        self.samples.clear()

    def drop_current(self) -> None:
        """Nedokončený soubor do průběhu nezapočítávat."""
        self.bytes_done -= self.current_done
        self.current_done = 0
        self.reset_speed()

    def average_speed(self) -> float | None:
        """Průměrná rychlost za posledních SLOW_WINDOW s; None = zatím málo dat."""
        now = time.monotonic()
        while self.slow_samples and now - self.slow_samples[0][0] > SLOW_WINDOW:
            self.slow_samples.popleft()
        if not self.slow_samples:
            return 0.0 if self.elapsed > SLOW_WINDOW else None     # nic nepřibylo celou minutu
        t0, b0 = self.slow_samples[0]
        span = now - t0
        if span <= 0 or span < SLOW_MIN_SPAN:
            return None
        return (self.sent - b0) / span

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def speed(self) -> float:
        """Bajty za sekundu, klouzavý průměr za posledních pár sekund."""
        now = time.monotonic()
        while self.samples and now - self.samples[0][0] > SPEED_WINDOW:
            self.samples.popleft()
        if len(self.samples) < 2:
            return 0.0
        (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0

    @property
    def eta(self) -> float | None:
        speed = self.speed
        remaining = self.bytes_total - self.bytes_done
        if speed <= 0:
            return None
        return remaining / speed

    @property
    def percent(self) -> float:
        if self.bytes_total:
            return min(self.bytes_done / self.bytes_total, 1.0) * 100
        total = self.files_total + self.delete_total
        return (self.files_done + self.deleted + self.failed) / total * 100 if total else 100.0

    @property
    def file_percent(self) -> float:
        return min(self.current_done / self.current_size, 1.0) * 100 if self.current_size else 0.0

    def log_text(self) -> str:
        return "\n".join(self.log_lines)


KIND_LABELS = {"direct": "Přímý přenos", "disk": "Přenos na disk"}


@dataclass
class ActiveTransfer:
    transfer_id: int
    pair_id: int
    progress: TransferProgress
    kind: str = "direct"                     # direct = NAS → NAS, disk = NAS → přenosový disk
    dest: str = ""                           # kam se kopíruje (zobrazí se v panelu)
    window: Window | None = None             # naplánovaný přenos: běží jen v tomto okně
    min_speed: int = 0                       # B/s; 0 = bez hlídání rychlosti (jen přímý přenos)
    min_speed_after: float = 0.0             # s od začátku, než se rychlost hodnotí (rozjezd)
    queued: bool = False                     # spuštěný z fronty (při nedostupném NAS2 se do ní vrátí)
    retry_at: datetime | None = None         # NAS2 byl nedostupný → další pokus z fronty
    unreachable: bool = False                # přenos skončil kvůli nedostupnému cíli
    checkpoint: float = field(default_factory=time.monotonic)
    meter: TrafficMeter | None = None        # historie přenesených dat pro grafy
    thread: threading.Thread | None = None

    @property
    def scheduled(self) -> bool:
        return self.window is not None

    def window_end(self) -> datetime | None:
        return self.window.end_after(datetime.now()) if self.window else None

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, "Přenos")


SPEED_AFTER_CHOICES = (1, 3, 5, 10)      # minuty rozjezdu, než se rychlost hodnotí


def rate(bps: float) -> str:
    """Rychlost čitelně: 214 kB/s, 1,2 MB/s."""
    return f"{bps / 1e3:.0f} kB/s" if bps < 1e6 else f"{bps / 1e6:.1f} MB/s".replace(".", ",")


def speed_limit() -> tuple[int, float]:
    """Minimální rychlost přímého přenosu z Nastavení: (B/s, sekundy rozjezdu); (0, 0) = vypnuto."""
    try:
        limit = int(db.get_setting("direct_min_speed", "0") or 0)
        after = int(db.get_setting("direct_min_speed_after", "3") or 3)
    except ValueError:
        return 0, 0.0
    return max(limit, 0), after * 60.0


def split_items(items: list[Item]) -> tuple[list[Item], list[Item]]:
    uploads = [i for i in items if i.category != EXTRA and i.src is not None]
    deletions = [i for i in items if i.category == EXTRA and i.tgt is not None]
    return uploads, deletions


class TransferRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[int, ActiveTransfer] = {}   # podle pair_id

    def active(self, pair_id: int) -> ActiveTransfer | None:
        with self._lock:
            return self._active.get(pair_id)

    def any_running(self) -> bool:
        with self._lock:
            return bool(self._active)

    def disk_running(self) -> ActiveTransfer | None:
        """Přenos na disk, který právě běží (u kteréhokoli páru)."""
        with self._lock:
            return next((j for j in self._active.values() if j.kind == "disk"), None)

    def cancel(self, pair_id: int) -> bool:
        job = self.active(pair_id)
        if job:
            job.progress.cancel.set()
            return True
        return False

    def direct_running(self) -> bool:
        with self._lock:
            return any(j.kind == "direct" for j in self._active.values())

    def save_all(self) -> None:
        """Uloží průběh běžících přenosů (při vypínání aplikace — po startu na něj navážou)."""
        with self._lock:
            jobs = list(self._active.values())
        for job in jobs:
            self._save_progress(job, force=True)

    @staticmethod
    def _save_progress(job: ActiveTransfer, force: bool = False) -> None:
        from app.apps.pairs import db as pairs_db

        now = time.monotonic()
        if not force and now - job.checkpoint < CHECKPOINT:
            return
        job.checkpoint = now
        try:
            pairs_db.save_transfer_progress(job.transfer_id, files_done=job.progress.files_done,
                                            bytes_done=job.progress.bytes_done, results=list(job.progress.results))
        except Exception:  # noqa: BLE001 — průběžný záznam nesmí shodit přenos
            logger.exception("%s #%d: průběh se nepodařilo uložit", job.label, job.transfer_id)

    def start(self, pair: dict, items: list[Item], target_scan_id: int, window: Window | None = None,
              queued: bool = False) -> int | None:
        """Přímý přenos NAS → NAS pro označené položky. S oknem = naplánovaný: po konci okna
        další soubor nezačne a přenos skončí jako „pozastavený“. Z fronty (queued) se pár při
        nedostupném NAS2 do fronty vrátí. None = u páru už něco běží."""
        from app.apps.pairs import db as pairs_db
        from app.apps.pairs.state import invalidate_scan

        uploads, deletions = split_items(items)
        waiting = (pairs_db.get_pair(pair["id"]) or {}).get("direct_queued")   # spuštěný ručně, i když čekal ve frontě

        def prepare(job: ActiveTransfer) -> None:
            pairs_db.dequeue(pair["id"], "direct")            # jinak by se později spustil ještě jednou sám

        def finish(job: ActiveTransfer, status: str, added: list[FileRec], removed_keys: list[str],
                   done_keys: list[str]) -> None:
            # co se povedlo, platí i při zrušení / chybě
            pairs_db.patch_scan(target_scan_id, added=added, removed_keys=removed_keys)
            pairs_db.set_direct(pair["id"], done_keys, marked=False)
            invalidate_scan(target_scan_id)
            if job.scheduled and status in ("done", "cancelled"):
                pairs_db.set_scheduled(pair["id"], False)     # vše prošlo (nebo zrušeno) → plán hotový
            if job.queued and job.unreachable:
                at = datetime.now() + RETRY_QUEUED
                pairs_db.set_queued(pair["id"], "direct", True, at=at)
                job.progress.log(f"Pár zůstává ve frontě, další pokus v {at:%H:%M}.")

        return self._launch(pair, "direct", uploads, deletions, dest="NAS2", window=window,
                            queued=queued or bool(waiting and not window),
                            make_target=lambda: self._make_target(pair), prepare=prepare, finish=finish)

    def start_disk(self, pair: dict, plan, *, script_name: str, make_script) -> int | None:
        """Přenos na disk: soubory ze záložky Kopírovat do <disk>/<slug>/.

        Zkopírované soubory se zapíší do záložky Na disku (Kopírovat se přepočítá — další várka jde
        na tentýž nebo jiný disk bez duplicit). Skript v kořeni disku a manifest .sync-plan popisují
        soubory páru, které na tomto disku opravdu leží (i z předchozích várek na stejný disk).
        `make_script(plan)` vytvoří text skriptu. None = u páru už něco běží, nebo se na disk právě
        kopíruje jiný pár."""
        from dataclasses import replace

        from app.apps.pairs import db as pairs_db

        uploads = [i for i in plan.selected if i.src is not None]
        root = disk.pair_dir(pair)
        manifest = root / disk.MANIFEST
        script = settings.disk_path / script_name

        source_root = settings.local_root / pair["source_path"].strip("/")

        def on_this_disk(items):
            """Soubory, které na tomto disku leží celé, s jejich skutečnou velikostí (skript ji kontroluje).
            Velikost musí odpovídat skenu nebo dnešnímu zdroji — jinak je to jiná verze z dřívějška."""
            found = []
            for i in items:
                size = disk.file_size(root / as_str(i.src.path))
                if size is None or (size != i.src.size and size != disk.file_size(source_root / as_str(i.src.path))):
                    continue
                found.append(i if size == i.src.size else replace(i, src=replace(i.src, size=size)))
            return found

        def write_script(disk_plan, job: ActiveTransfer, with_manifest: bool) -> None:
            script.write_text(make_script(disk_plan), encoding="utf-8")
            if with_manifest:
                manifest.write_text(
                    f"PLAN={disk_plan.plan_hash()}\nCREATED={time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
                job.progress.log(f"Skript {script_name} a {disk.MANIFEST} obsahují {len(disk_plan.selected)} souborů "
                                 f"páru na disku (plán {disk_plan.plan_hash()}).")

        def prepare(job: ActiveTransfer) -> None:
            pairs_db.dequeue(pair["id"], "disk")
            root.mkdir(parents=True, exist_ok=True)
            # během kopírování: skript se vším, co na disku bude; manifest až na konci
            write_script(replace(plan, selected=on_this_disk(plan.comparison.ondisk) + uploads), job,
                         with_manifest=False)
            manifest.unlink(missing_ok=True)
            job.progress.log(f"Skript uložen: {script}")

        def finish(job: ActiveTransfer, status: str, added: list[FileRec], removed_keys: list[str],
                   done_keys: list[str]) -> None:
            from app.apps.pairs.state import load_overview

            pairs_db.add_ondisk(pair["id"], done_keys)       # i po zrušení: co se zkopírovalo, na disku je
            st = load_overview().get(pair["id"])
            if st and st.plan:
                write_script(replace(st.plan, selected=on_this_disk(st.plan.comparison.ondisk)), job,
                             with_manifest=True)

        return self._launch(pair, "disk", uploads, [], dest=str(root),
                            make_target=lambda: LocalTarget(str(root)), prepare=prepare, finish=finish)

    def _launch(self, pair: dict, kind: str, uploads: list[Item], deletions: list[Item], *, dest: str,
                make_target, prepare, finish, window: Window | None = None, queued: bool = False) -> int | None:
        from app.apps.pairs import db as pairs_db

        bytes_total = sum(i.src.size for i in uploads)
        with self._lock:
            if pair["id"] in self._active:
                return None
            if kind == "disk" and any(j.kind == "disk" for j in self._active.values()):
                return None                          # na disk vždy jen jeden přenos
            transfer_id = pairs_db.create_transfer(
                pair["id"], kind=kind, files_total=len(uploads), bytes_total=bytes_total,
                delete_total=len(deletions), scheduled=window is not None,
            )
            progress = TransferProgress(files_total=len(uploads), bytes_total=bytes_total,
                                        delete_total=len(deletions))
            job = ActiveTransfer(transfer_id, pair["id"], progress, kind=kind, dest=dest, window=window,
                                 queued=queued)
            if kind == "direct":
                job.min_speed, job.min_speed_after = speed_limit()
            job.thread = threading.Thread(
                target=self._run, args=(job, pair, uploads, deletions, make_target, prepare, finish),
                daemon=True, name=f"transfer-{transfer_id}",
            )
            self._active[pair["id"]] = job
        job.thread.start()
        logger.info("%s #%d (pár %d): %d souborů, %d ke smazání",
                    job.label, transfer_id, pair["id"], len(uploads), len(deletions))
        return transfer_id

    # --- běh ---

    @staticmethod
    def _check_window(job: ActiveTransfer) -> None:
        if job.window and not job.window.contains(datetime.now()):
            raise WindowClosed()
        if job.progress.slow:
            raise TooSlow()

    @staticmethod
    def _watch_speed(job: ActiveTransfer) -> None:
        """Po rozjezdu: průměr za poslední minutu pod limitem → po dokončení souboru konec."""
        progress = job.progress
        if not job.min_speed or progress.slow or progress.elapsed < job.min_speed_after:
            return
        avg = progress.average_speed()
        if avg is not None and avg < job.min_speed:
            progress.slow = (avg, job.min_speed)
            progress.log(f"Rychlost {rate(avg)} je pod limitem {rate(job.min_speed)} — "
                         "rozpracovaný soubor se dokončí a přenos se zastaví.")

    def _with_reconnect(self, job: ActiveTransfer, target, action):
        """Provede akci s jedním souborem; při výpadku spojení počká na jeho obnovení a zopakuje ji."""
        progress = job.progress
        futile, best, progress.resumed_from = 0, -1, 0
        while True:
            try:
                return action()
            except (TransferCancelled, WindowClosed):
                raise
            except Exception as e:  # noqa: BLE001
                if not target.connection_lost(e):
                    raise
                # posun = cíl má potvrzený větší kus souboru než minule (odeslaná data nic neříkají)
                futile = 1 if progress.resumed_from > best else futile + 1
                best = max(best, progress.resumed_from)
                if futile > RECONNECT_FUTILE:
                    raise                            # spojení jde navázat, ale tenhle soubor ho pokaždé shodí
                if futile > 1:
                    progress.cancel.wait(RECONNECT_PAUSES[min(futile - 2, len(RECONNECT_PAUSES) - 1)])
                self._reconnect(job, target, e)

    def _reconnect(self, job: ActiveTransfer, target, reason: Exception) -> None:
        progress = job.progress
        phase, progress.phase = progress.phase, "Čekám na spojení s NAS2"
        progress.reset_speed()
        progress.log(f"Spojení vypadlo ({reason}) — čekám na obnovení, nejdéle {RECONNECT_FOR / 60:.0f} min.")
        deadline, rejected, attempt = time.monotonic() + RECONNECT_FOR, 0, 0
        while True:
            progress.check_cancel()
            if job.window and not job.window.contains(datetime.now()):
                raise WindowClosed()
            try:
                target.close()
                target.connect()
                break
            except Exception as e:  # noqa: BLE001
                rejected += isinstance(e, AuthError)      # po startu NASu může přihlášení chvíli selhávat
                pause = RECONNECT_PAUSES[min(attempt, len(RECONNECT_PAUSES) - 1)]
                attempt += 1
                if rejected >= 3 or time.monotonic() + pause > deadline:
                    raise ConnectionLost(f"Spojení s NAS2 se nepodařilo obnovit: {e}") from e
            progress.cancel.wait(pause)
        progress.log("Spojení obnoveno, pokračuji.")
        progress.phase = phase
        # výpadek se nepočítá do hlídání minimální rychlosti ani do rychlosti v grafech
        progress.slow_samples.clear()
        progress.slow_samples.append((time.monotonic(), progress.sent))

    @staticmethod
    def _delete(progress: TransferProgress, target, item: Item, rel: str) -> None:
        if target.size(rel) is None:
            progress.result(rel, "gone", size=item.tgt.size)
        else:
            target.remove(rel)
            target.remove_empty_dirs(posixpath.dirname(rel))
            progress.result(rel, "deleted", size=item.tgt.size)

    def _make_target(self, pair: dict):
        host_id = pair["target_host_id"]
        if host_id:
            host = db.query_one("SELECT * FROM hosts WHERE id = :id", {"id": host_id})
            if not host:
                raise RuntimeError("SSH host cíle neexistuje.")
            return SftpTarget(host, pair["target_path"])
        return LocalTarget(str(settings.local_root / pair["target_path"].strip("/")))

    def _run(self, job: ActiveTransfer, pair: dict, uploads: list[Item], deletions: list[Item],
             make_target, prepare, finish) -> None:
        from app.apps.pairs import db as pairs_db

        progress = job.progress
        status, error = "failed", None
        added: list[FileRec] = []
        removed_keys: list[str] = []
        done_keys: list[str] = []
        target = None
        source_root = settings.local_root / pair["source_path"].strip("/")
        try:
            if prepare:
                prepare(job)
            target = make_target()
            target.connect()
            failures_in_row = 0

            for no, item in enumerate(deletions, 1):     # nejdřív mazání — je rychlé a uvolní místo
                progress.check_cancel()
                self._check_window(job)
                progress.current_no = no
                rel = as_str(item.tgt.path)
                progress.phase, progress.current, progress.current_size, progress.current_done = "Mažu", rel, 0, 0
                try:
                    self._with_reconnect(job, target, lambda: self._delete(progress, target, item, rel))
                    progress.deleted += 1
                    removed_keys.append(item.key)
                    done_keys.append(item.key)
                    failures_in_row = 0
                except OSError as e:
                    progress.failed += 1
                    failures_in_row += 1
                    progress.errors.append(f"{rel}: {e}")
                    progress.result(rel, "error", f"mazání: {e}", size=item.tgt.size)
                    if failures_in_row >= MAX_FAILURES_IN_ROW:
                        raise RuntimeError(f"{failures_in_row} chyb za sebou — přenos ukončen: {e}")

            job.meter = TrafficMeter(job.pair_id, job.kind)
            for no, item in enumerate(uploads, 1):
                progress.check_cancel()
                self._check_window(job)
                progress.current_no = no
                rel = as_str(item.src.path)
                try:
                    rec = self._with_reconnect(job, target,
                                               lambda: self._upload(job, target, source_root, item, rel))
                    added.append(rec)
                    if job.kind == "direct" and item.tgt is not None and item.tgt.path != item.src.path:
                        # konflikt s jinak zapsaným názvem na cíli (NFC/NFD) — starou verzi odstranit
                        try:
                            target.remove(as_str(item.tgt.path))
                        except Exception:  # noqa: BLE001 — nový soubor už na cíli je
                            pass
                    removed_keys += {item.key, item.tgt.key} if item.tgt is not None else {item.key}
                    done_keys.append(item.key)
                    progress.files_done += 1
                    failures_in_row = 0
                    job.meter.update(progress.sent, progress.files_done - progress.skipped)
                    self._save_progress(job)
                except (TransferCancelled, WindowClosed, ConnectionLost):
                    raise
                except Exception as e:  # noqa: BLE001 — chyba jednoho souboru nesmí zastavit ostatní
                    progress.failed += 1
                    failures_in_row += 1
                    progress.errors.append(f"{rel}: {e}")
                    progress.result(rel, "error", str(e), size=item.src.size)
                    if failures_in_row >= MAX_FAILURES_IN_ROW:
                        kind = ConnectionLost if target.connection_lost(e) else RuntimeError
                        raise kind(f"{failures_in_row} chyb za sebou — přenos ukončen: {e}")
            status = "done"
        except TransferCancelled as e:
            status, error = "cancelled", str(e)
        except WindowClosed:
            status = "paused"
            progress.log(f"Okno {job.window.label} skončilo — zbytek pokračuje v dalším okně.")
        except TooSlow:
            status = "slow"
            avg, limit = progress.slow
            error = f"Průměrná rychlost {rate(avg)} byla pod limitem {rate(limit)} (pomalé připojení)."
        except Exception as e:  # noqa: BLE001
            job.unreachable = isinstance(e, ConnectionLost) or (
                target is not None and target.connection_lost(e) and not isinstance(e, AuthError))
            error = str(e) if job.unreachable or isinstance(e, AuthError) else f"{e}\n\n{traceback.format_exc()}"
            progress.log(f"CHYBA: {e}")
        finally:
            if target is not None:
                try:
                    target.close()
                except Exception:
                    pass
            if job.meter:
                job.meter.update(progress.sent, progress.files_done - progress.skipped, force=True)
            if progress.skipped:
                progress.log(f"Už bylo na cíli (přeskočeno): {progress.skipped}")
            try:
                finish(job, status, added, removed_keys, done_keys)
            except Exception as e:  # noqa: BLE001
                logger.exception("%s #%d: nepodařilo se dokončit", job.label, job.transfer_id)
                progress.log(f"CHYBA při dokončení: {e}")
                if status == "done":
                    status, error = "failed", f"Přenos doběhl, ale nepodařilo se ho dokončit: {e}"
            if status == "done" and progress.failed:
                error = f"{progress.failed} položek se nepodařilo přenést:\n" + "\n".join(progress.errors[:50])
            try:
                pairs_db.finish_transfer(
                    job.transfer_id, status=status, files_done=progress.files_done, bytes_done=progress.bytes_done,
                    deleted=progress.deleted, failed=progress.failed, error=error, log=progress.log_text(),
                    results=progress.results,
                )
            except Exception:
                logger.exception("%s #%d: nepodařilo se zapsat stav", job.label, job.transfer_id)
            with self._lock:
                self._active.pop(job.pair_id, None)
            from .scheduler import scheduler
            scheduler.wake()                      # disk / spojení je volné → hned další pár z fronty
            logger.info("%s #%d skončil: %s, přeneseno %d, smazáno %d, chyb %d, %.0f s",
                        job.label, job.transfer_id, status, progress.files_done, progress.deleted, progress.failed,
                        progress.elapsed)

    def _upload(self, job: ActiveTransfer, target, source_root, item: Item, rel: str) -> FileRec:
        """Přenese soubor; chybu zápisu zkusí znovu (naváže), výpadek spojení řeší `_with_reconnect`."""
        progress = job.progress
        progress.phase = "Kopíruji" if job.kind == "disk" else "Nahrávám"
        progress.current, progress.current_size, progress.current_done = rel, item.src.size, 0
        local = os.path.join(source_root, rel)
        for attempt in range(1, FILE_RETRIES + 1):
            progress.check_cancel()
            job.meter.update(progress.sent, progress.files_done - progress.skipped)
            try:
                return self._send(job, target, local, item, rel)
            except TransferCancelled:
                raise
            except Exception as e:  # noqa: BLE001
                progress.drop_current()
                # čekání na další pokus se do rychlosti v grafech nepočítá
                job.meter.update(progress.sent, progress.files_done - progress.skipped, force=True)
                if target.connection_lost(e) or isinstance(e, SourceChanged) or not os.path.lexists(local):
                    raise
                progress.log(f"Pokus {attempt}/{FILE_RETRIES} u {rel} selhal: {e}")
                if attempt == FILE_RETRIES:
                    raise
            progress.cancel.wait(2 * attempt)
        raise AssertionError("nedosažitelné")

    def _send(self, job: ActiveTransfer, target, local: str, item: Item, rel: str) -> FileRec:
        progress = job.progress
        st = os.stat(local)
        size, mtime = st.st_size, st.st_mtime
        done = FileRec(rel.encode("utf-8", "surrogateescape"), item.key, size, mtime)
        part = part_name(rel)
        progress.current_size = size
        if target.size(rel) == size:
            # už je na cíli celý (navázání po přerušení) — nekopírovat znovu
            progress.skipped += 1
            progress.result(rel, "skipped", size=size)
            progress.bytes_done += size
            progress.reset_speed()                   # skok o přeskočená data nemá zkreslit rychlost
            return done
        target.makedirs(posixpath.dirname(rel))
        offset = self._resume_offset(progress, target, local, part, rel, size)
        progress.resumed_from = offset
        if offset:
            progress.bytes_done += offset
            progress.current_done = offset
            progress.reset_speed()                   # skok o navázaná data nemá zkreslit rychlost
        file_started, file_sent = time.monotonic(), progress.sent
        with open(local, "rb") as src, target.open_write(part, offset) as dst:
            src.seek(offset)
            while True:
                progress.check_cancel()
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                dst.write(chunk)
                progress.add_bytes(len(chunk))
                self._watch_speed(job)
                job.meter.update(progress.sent, progress.files_done - progress.skipped)
            target.finish_write(dst)
        after = os.stat(local)
        if (after.st_size, after.st_mtime_ns) != (size, st.st_mtime_ns):
            target.remove(part)
            raise SourceChanged("Soubor se na zdroji během kopírování změnil — přenese se příště.")
        if target.size(part) != size:
            raise OSError(f"velikost po nahrání nesedí ({target.size(part)} ≠ {size})")
        target.replace(part, rel)
        try:
            target.set_mtime(rel, mtime)
        except Exception as e:  # noqa: BLE001 — soubor je na cíli celý, čas změny se k porovnání nepoužívá
            progress.log(f"{rel}: čas změny se nepodařilo nastavit ({e})")
        took = time.monotonic() - file_started
        progress.result(rel, "ok", size=size, speed=(progress.sent - file_sent) / took if took > 0 else None)
        return done

    @staticmethod
    def _resume_offset(progress: TransferProgress, target, local: str, part: str, rel: str, size: int) -> int:
        """Odkud navázat. Rozpracovaný soubor může být z jiné verze zdroje (nebo mít konec poškozený
        výpadkem proudu) — naváže se, jen když jeho konec odpovídá zdroji."""
        offset = target.size(part) or 0
        if not offset or offset > size:
            return 0
        length = min(offset, RESUME_CHECK)
        with open(local, "rb") as src:
            src.seek(offset - length)
            same = src.read(length) == target.read_range(part, offset - length, length)
        progress.log(f"Navazuji {rel} od {offset} B" if same else
                     f"{rel}: rozpracovaná kopie neodpovídá zdroji — začínám znovu")
        return offset if same else 0


def recover_interrupted() -> int:
    from app.apps.pairs import db as pairs_db

    return pairs_db.recover_interrupted_transfers()


transfer_runner = TransferRunner()
