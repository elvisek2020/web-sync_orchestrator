"""Přenosy na pozadí: přímý přenos NAS → NAS (nahrání označených souborů a smazání označených
přebývajících) a přenos na disk (plán páru do <disk>/<slug>/ místo kroku to-disk skriptu).

Zásady:
- běží na pozadí ve vlákně; průběh je v paměti (UI se ptá každou sekundu);
- soubor se nahrává pod dočasným názvem (.jmeno.syncpart) a přejmenuje se až celý —
  na cíli nikdy nezůstane napůl nahraný soubor; přerušené nahrávání příště naváže;
- chyba jednoho souboru přenos nezastaví, výpadek spojení se zkusí znovu (navázáním);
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
from datetime import datetime

from app import db
from app.config import settings
from app.core.keys import FileRec
from app.core.plan import EXTRA, Item

from . import disk
from .targets import LocalTarget, SftpTarget, as_str, part_name
from .traffic import TrafficMeter
from .window import Window

logger = logging.getLogger("sync.transfer")

CHUNK = 256 * 1024
FILE_RETRIES = 3
SPEED_WINDOW = 5.0            # sekund pro klouzavý průměr rychlosti
MAX_FAILURES_IN_ROW = 5       # pak se přenos ukončí (nejspíš je cíl nedostupný)
SLOW_WINDOW = 60.0            # sekund: průměr rychlosti pro hlídání minimální rychlosti
SLOW_MIN_SPAN = 10.0          # sekund dat nejméně, než se průměr hodnotí


class TransferCancelled(Exception):
    pass


class WindowClosed(Exception):
    """Naplánovaný přenos: okno skončilo — rozpracovaný soubor se dokončil, další už nezačne."""


class TooSlow(Exception):
    """Průměrná rychlost byla pod limitem — rozpracovaný soubor se dokončil, další už nezačne."""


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
        self.samples.append((now, self.bytes_done))
        self.slow_samples.append((now, self.sent))
        while self.slow_samples and now - self.slow_samples[0][0] > SLOW_WINDOW:
            self.slow_samples.popleft()

    def reset_speed(self) -> None:
        """Skok v počtu bajtů (navázání, přeskočený soubor) nemá zkreslit zobrazenou rychlost."""
        self.samples.clear()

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

    def start(self, pair: dict, items: list[Item], target_scan_id: int, window: Window | None = None) -> int | None:
        """Přímý přenos NAS → NAS pro označené položky. S oknem = naplánovaný: po konci okna
        další soubor nezačne a přenos skončí jako „pozastavený“. None = u páru už něco běží."""
        from app.apps.pairs import db as pairs_db
        from app.apps.pairs.state import invalidate_scan

        uploads, deletions = split_items(items)

        def finish(job: ActiveTransfer, status: str, added: list[FileRec], removed_keys: list[str],
                   done_keys: list[str]) -> None:
            # co se povedlo, platí i při zrušení / chybě
            pairs_db.patch_scan(target_scan_id, added=added, removed_keys=removed_keys)
            pairs_db.set_direct(pair["id"], done_keys, marked=False)
            invalidate_scan(target_scan_id)
            if job.scheduled and status in ("done", "cancelled"):
                pairs_db.set_scheduled(pair["id"], False)     # vše prošlo (nebo zrušeno) → plán hotový

        return self._launch(pair, "direct", uploads, deletions, dest="NAS2", window=window,
                            make_target=lambda: self._make_target(pair), prepare=None, finish=finish)

    def start_disk(self, pair: dict, plan, *, script_name: str, make_script) -> int | None:
        """Přenos na disk: soubory ze záložky Kopírovat do <disk>/<slug>/.

        Zkopírované soubory se zapíší do záložky Na disku (Kopírovat se přepočítá — další várka jde
        na tentýž nebo jiný disk bez duplicit). Skript v kořeni disku a manifest .sync-plan popisují
        soubory páru, které na tomto disku opravdu leží (i z předchozích várek na stejný disk).
        `make_script(plan)` vytvoří text skriptu. None = u páru už něco běží, nebo se na disk právě
        kopíruje jiný pár."""
        from dataclasses import replace

        uploads = [i for i in plan.selected if i.src is not None]
        root = disk.pair_dir(pair)
        manifest = root / disk.MANIFEST
        script = settings.disk_path / script_name

        def on_this_disk(items):
            return [i for i in items if disk.is_file(root / as_str(i.src.path))]

        def write_script(disk_plan, job: ActiveTransfer, with_manifest: bool) -> None:
            script.write_text(make_script(disk_plan), encoding="utf-8")
            if with_manifest:
                manifest.write_text(
                    f"PLAN={disk_plan.plan_hash()}\nCREATED={time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
                job.progress.log(f"Skript {script_name} a {disk.MANIFEST} obsahují {len(disk_plan.selected)} souborů "
                                 f"páru na disku (plán {disk_plan.plan_hash()}).")

        def prepare(job: ActiveTransfer) -> None:
            root.mkdir(parents=True, exist_ok=True)
            # během kopírování: skript se vším, co na disku bude; manifest až na konci
            write_script(replace(plan, selected=on_this_disk(plan.comparison.ondisk) + uploads), job,
                         with_manifest=False)
            manifest.unlink(missing_ok=True)
            job.progress.log(f"Skript uložen: {script}")

        def finish(job: ActiveTransfer, status: str, added: list[FileRec], removed_keys: list[str],
                   done_keys: list[str]) -> None:
            from app.apps.pairs import db as pairs_db
            from app.apps.pairs.state import load_overview

            pairs_db.add_ondisk(pair["id"], done_keys)       # i po zrušení: co se zkopírovalo, na disku je
            st = load_overview().get(pair["id"])
            if st and st.plan:
                write_script(replace(st.plan, selected=on_this_disk(st.plan.comparison.ondisk)), job,
                             with_manifest=True)

        return self._launch(pair, "disk", uploads, [], dest=str(root),
                            make_target=lambda: LocalTarget(str(root)), prepare=prepare, finish=finish)

    def _launch(self, pair: dict, kind: str, uploads: list[Item], deletions: list[Item], *, dest: str,
                make_target, prepare, finish, window: Window | None = None) -> int | None:
        from app.apps.pairs import db as pairs_db

        bytes_total = sum(i.src.size for i in uploads)
        with self._lock:
            if pair["id"] in self._active:
                return None
            if kind == "disk" and any(j.kind == "disk" for j in self._active.values()):
                return None                          # na disk vždy jen jeden přenos
            transfer_id = pairs_db.create_transfer(
                pair["id"], kind=kind, files_total=len(uploads), bytes_total=bytes_total,
                delete_total=len(deletions),
            )
            progress = TransferProgress(files_total=len(uploads), bytes_total=bytes_total,
                                        delete_total=len(deletions))
            job = ActiveTransfer(transfer_id, pair["id"], progress, kind=kind, dest=dest, window=window)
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
                    if target.size(rel) is None:
                        progress.result(rel, "gone", size=item.tgt.size)
                    else:
                        target.remove(rel)
                        target.remove_empty_dirs(posixpath.dirname(rel))
                        progress.result(rel, "deleted", size=item.tgt.size)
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
                    rec = self._upload(job, target, source_root, item, rel)
                    added.append(rec)
                    if job.kind == "direct" and item.tgt is not None and item.tgt.path != item.src.path:
                        # konflikt s jinak zapsaným názvem na cíli (NFC/NFD) — starou verzi odstranit
                        try:
                            target.remove(as_str(item.tgt.path))
                        except OSError:
                            pass
                    removed_keys.append(item.key)
                    done_keys.append(item.key)
                    progress.files_done += 1
                    failures_in_row = 0
                    job.meter.update(progress.sent, progress.files_done - progress.skipped)
                except TransferCancelled:
                    raise
                except Exception as e:  # noqa: BLE001 — chyba jednoho souboru nesmí zastavit ostatní
                    progress.failed += 1
                    failures_in_row += 1
                    progress.errors.append(f"{rel}: {e}")
                    progress.result(rel, "error", str(e), size=item.src.size)
                    progress.bytes_done -= progress.current_done          # nezapočítávat nedokončený soubor
                    if failures_in_row >= MAX_FAILURES_IN_ROW:
                        raise RuntimeError(f"{failures_in_row} chyb za sebou — přenos ukončen: {e}")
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
            error = f"{e}\n\n{traceback.format_exc()}"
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
        progress = job.progress
        local = os.path.join(source_root, rel)
        st = os.stat(local)
        size, mtime = st.st_size, st.st_mtime
        part = part_name(rel)
        phase = "Kopíruji" if job.kind == "disk" else "Nahrávám"
        progress.phase, progress.current, progress.current_size, progress.current_done = phase, rel, size, 0
        if target.size(rel) == size:
            # už je na cíli celý (navázání po přerušení) — nekopírovat znovu
            progress.skipped += 1
            progress.result(rel, "skipped", size=size)
            progress.bytes_done += size
            progress.reset_speed()                   # skok o přeskočená data nemá zkreslit rychlost
            return FileRec(rel.encode("utf-8", "surrogateescape"), item.key, size, mtime)
        target.makedirs(posixpath.dirname(rel))

        last_error: Exception | None = None
        for attempt in range(1, FILE_RETRIES + 1):
            progress.check_cancel()
            job.meter.update(progress.sent, progress.files_done - progress.skipped)
            try:
                offset = target.size(part) or 0
                if offset > size:
                    offset = 0                                      # rozpracovaná verze je větší → znovu
                if offset:
                    progress.log(f"Navazuji {rel} od {offset} B")
                progress.bytes_done += offset - progress.current_done
                progress.current_done = offset
                if offset:
                    progress.reset_speed()       # skok o navázaná data nemá zkreslit rychlost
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
                if target.size(part) != size:
                    raise OSError(f"velikost po nahrání nesedí ({target.size(part)} ≠ {size})")
                target.replace(part, rel)
                target.set_mtime(rel, mtime)
                took = time.monotonic() - file_started
                progress.result(rel, "ok", size=size,
                                speed=(progress.sent - file_sent) / took if took > 0 else None)
                return FileRec(rel.encode("utf-8", "surrogateescape"), item.key, size, mtime)
            except TransferCancelled:
                raise
            except Exception as e:  # noqa: BLE001 — výpadek spojení: znovu připojit a navázat
                last_error = e
                # čekání na nové spojení se do rychlosti v grafech nepočítá
                job.meter.update(progress.sent, progress.files_done - progress.skipped, force=True)
                progress.log(f"Pokus {attempt}/{FILE_RETRIES} u {rel} selhal: {e}")
                if attempt < FILE_RETRIES:
                    time.sleep(2 * attempt)
                    try:
                        target.close()
                        target.connect()
                    except Exception as ce:  # noqa: BLE001
                        last_error = ce
        raise last_error or OSError("nahrání selhalo")


def recover_interrupted() -> int:
    from app.apps.pairs import db as pairs_db

    return pairs_db.recover_interrupted_transfers()


transfer_runner = TransferRunner()
