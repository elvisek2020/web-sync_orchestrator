"""Spolehlivost dlouhých přenosů: výpadky spojení, chyby zápisu, změněný zdroj, restart aplikace."""
from __future__ import annotations

import os
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.apps.pairs import db as pairs_db
from app.apps.pairs import direct_jobs
from app.apps.pairs.state import load_overview
from app.apps.settings import db as settings_db
from app.main import app
from app.scan.runner import runner
from app.transfer import runner as transfer_module
from app.transfer.runner import ActiveTransfer, TransferProgress, transfer_runner
from app.transfer.scheduler import scheduler
from app.transfer.targets import SftpTarget, part_name

from .conftest import wait_for_scans, write_file
from .sftp_server import SftpServer
from .test_disk_transfer import disk_root  # noqa: F401 — fixture
from .test_transfer import wait_for_transfer

MB = 1024 * 1024


@pytest.fixture()
def nas2(temp_db, tmp_path, monkeypatch):
    root = tmp_path / "nas2"
    root.mkdir()
    server = SftpServer(root)
    settings_db.save_host(None, **server.host)
    monkeypatch.setattr(transfer_module, "RECONNECT_PAUSES", (0.05,))
    yield server
    server.close()


def _pair(root, name: str, files: dict[str, bytes], *, remote: bool = True) -> int:
    for rel, data in files.items():
        write_file(root, f"{name}/{rel}", data)
    pid = pairs_db.save_pair(None, {
        "name": name, "source_host_id": None, "source_path": name,
        "target_host_id": 1 if remote else None, "target_path": f"/{name}" if remote else f"tgt{name}"})
    return pid


def _scan(pid: int):
    runner.start_pair(pid)
    wait_for_scans()
    return load_overview().get(pid)


def _enqueue(*pids: int) -> None:
    ov = load_overview()
    direct_jobs.enqueue([ov.get(p) for p in pids])


def test_rejected_write_is_retried_without_a_hole(temp_db, nas2):
    data = {"maly.mkv": os.urandom(MB), "velky.mkv": os.urandom(20 * MB)}
    pid = _pair(temp_db, "A", data)
    (nas2.root / "A").mkdir()
    st = _scan(pid)
    for name, at in (("maly.mkv", 500_000), ("velky.mkv", 9 * MB)):
        pairs_db.set_direct(pid, [name], marked=True)
        nas2.reject_write_at = at
        st = load_overview().get(pid)
        transfer_runner.start(st.pair, st.plan.comparison.direct, st.target.current["id"])
        wait_for_transfer()
        t = pairs_db.last_transfer(pid)
        assert t["status"] == "done" and t["failed"] == 0 and "Pokus 1/3" in t["log"]
        assert (nas2.root / "A" / name).read_bytes() == data[name]
    assert "Navazuji velky.mkv" in t["log"]                       # navázalo na potvrzenou část


def test_connection_drop_waits_and_continues(temp_db, nas2):
    data = {f"{i}.mkv": os.urandom(3 * MB) for i in range(3)}
    pid = _pair(temp_db, "A", data)
    (nas2.root / "A").mkdir()
    _scan(pid)
    nas2.drop_after, nas2.refuse_after_drop = 4 * MB, 3                      # výpadek uprostřed 2. souboru, pak 3× nejde připojit
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert t["status"] == "done" and t["files_done"] == 3 and t["failed"] == 0
    assert t["bytes_done"] == 9 * MB
    assert "Spojení vypadlo" in t["log"] and "Spojení obnoveno" in t["log"]
    for name, content in data.items():
        assert (nas2.root / "A" / name).read_bytes() == content
    assert not list((nas2.root / "A").glob(".*"))


def test_unreachable_nas_keeps_pairs_in_queue_and_retries_later(temp_db, nas2, monkeypatch):
    a, b = _pair(temp_db, "A", {"a.mkv": b"a" * MB}), _pair(temp_db, "B", {"b.mkv": b"b"})
    for name in "AB":
        (nas2.root / name).mkdir()
    for pid in (a, b):
        _scan(pid)
    monkeypatch.setattr(transfer_module, "RECONNECT_FOR", 0.3)
    nas2.drop_after, nas2.refuse_after_drop = MB // 2, 10**6
    _enqueue(a, b)
    wait_for_transfer()
    assert scheduler.direct_tick() == b                           # další pár to zkusí a taky se vrátí
    wait_for_transfer()
    assert "nepodařilo obnovit" in pairs_db.last_transfer(a)["error"]
    assert pairs_db.last_transfer(a)["status"] == "failed" and "zůstává ve frontě" in pairs_db.last_transfer(a)["log"]
    assert [p["id"] for p in pairs_db.queue("direct")] == [a, b]
    assert pairs_db.direct_for_pair(a) and scheduler.direct_tick() is None         # čeká se 15 minut
    with TestClient(app) as client:
        assert "NAS2 nebyl dostupný, další pokus" in client.get("/").text
        assert "NAS2 nebyl dostupný, další pokus" in client.get(f"/pary/{a}").text
    nas2.refuse = 0
    db.execute("UPDATE pairs SET direct_queued = :t", {"t": (datetime.now() - timedelta(minutes=1)).isoformat()})
    assert scheduler.direct_tick() == a
    wait_for_transfer()
    assert scheduler.direct_tick() == b
    wait_for_transfer()
    assert (nas2.root / "A/a.mkv").read_bytes() == b"a" * MB and (nas2.root / "B/b.mkv").exists()


def test_wrong_password_fails_at_once_and_leaves_queue(temp_db, nas2):
    pid = _pair(temp_db, "A", {"a.mkv": b"a"})
    (nas2.root / "A").mkdir()
    _scan(pid)
    db.execute("UPDATE hosts SET password = 'spatne'")
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert t["status"] == "failed" and "Přihlášení" in t["error"] and "Traceback" not in t["error"]
    assert pairs_db.queue("direct") == []
    with TestClient(app) as client:
        page = client.get("/").text
        assert "Přímý přenos selhal" in page and "Přihlášení" in page


def test_part_of_another_version_is_not_resumed(temp_db, nas2):
    pid = _pair(temp_db, "A", {"f.mkv": b"B" * (3 * MB)})
    (nas2.root / "A").mkdir()
    (nas2.root / "A" / part_name("f.mkv")).write_bytes(b"A" * MB)  # zbytek po staré verzi souboru
    _scan(pid)
    _enqueue(pid)
    wait_for_transfer()
    assert (nas2.root / "A/f.mkv").read_bytes() == b"B" * (3 * MB)
    assert "začínám znovu" in pairs_db.last_transfer(pid)["log"]


def test_matching_part_is_resumed(temp_db, nas2):
    data = os.urandom(3 * MB)
    pid = _pair(temp_db, "A", {"f.mkv": data})
    (nas2.root / "A").mkdir()
    (nas2.root / "A" / part_name("f.mkv")).write_bytes(data[:2 * MB])
    _scan(pid)
    nas2.written = 0
    _enqueue(pid)
    wait_for_transfer()
    assert (nas2.root / "A/f.mkv").read_bytes() == data and nas2.written == MB


def test_source_changed_during_copy_is_reported(temp_db, nas2, monkeypatch):
    pid = _pair(temp_db, "A", {"f.mkv": b"x" * MB, "g.mkv": b"g"})
    (nas2.root / "A").mkdir()
    _scan(pid)
    real = SftpTarget.finish_write

    def finish_write(self, f):
        real(self, f)
        if (temp_db / "A/f.mkv").stat().st_size == MB:
            write_file(temp_db, "A/f.mkv", b"y" * (MB + 1))

    monkeypatch.setattr(SftpTarget, "finish_write", finish_write)
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert t["failed"] == 1 and t["files_done"] == 1 and "během kopírování změnil" in t["error"]
    assert [p.name for p in (nas2.root / "A").iterdir()] == ["g.mkv"]


def test_failed_mtime_does_not_upload_again(temp_db, nas2, monkeypatch):
    pid = _pair(temp_db, "A", {"f.mkv": b"x" * MB})
    (nas2.root / "A").mkdir()
    _scan(pid)
    monkeypatch.setattr(SftpTarget, "set_mtime", lambda *a: (_ for _ in ()).throw(PermissionError("utime")))
    nas2.written = 0
    _enqueue(pid)
    wait_for_transfer()
    assert pairs_db.last_transfer(pid)["failed"] == 0 and nas2.written == MB


def test_missing_source_does_not_spoil_progress(temp_db):
    pid = _pair(temp_db, "A", {"a.mkv": b"a" * 5000, "b.mkv": b"b" * 10, "c.mkv": b"c" * 10}, remote=False)
    (temp_db / "tgtA").mkdir()
    _scan(pid)
    for name in ("b.mkv", "c.mkv"):
        (temp_db / "A" / name).unlink()
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert (t["files_done"], t["failed"], t["bytes_done"]) == (1, 2, 5000)


def test_disk_transfer_continues_after_restart(temp_db, disk_root):  # noqa: F811
    from app.apps.pairs.disk_jobs import start

    pid = _pair(temp_db, "A", {f"{i}.mkv": b"x" * 10 for i in range(3)}, remote=False)
    (temp_db / "tgtA").mkdir()
    st = _scan(pid)
    # stav po pádu: přenos „běží“, dva soubory už na disku, třetí ne
    tid = pairs_db.create_transfer(pid, kind="disk", files_total=3, bytes_total=30, delete_total=0)
    for i in range(2):
        write_file(disk_root, f"{st.pair['slug']}/{i}.mkv", b"x" * 10)
    job = ActiveTransfer(tid, pid, TransferProgress(files_done=2, bytes_done=20), kind="disk")
    job.progress.result("0.mkv", "ok", size=10)
    job.progress.result("1.mkv", "skipped", size=10)
    job.progress.result("2.mkv", "error", "spadlo", size=10)
    transfer_runner._active[pid] = job
    transfer_runner.save_all()                                    # uložení při vypnutí
    transfer_runner._active.pop(pid)

    assert pairs_db.recover_interrupted_transfers() == 1
    assert pairs_db.ondisk_for_pair(pid) == {"0.mkv", "1.mkv"}
    assert [p["id"] for p in pairs_db.disk_queue()] == [pid]
    assert scheduler.disk_tick() == pid                           # pokračuje samo jen zbytkem
    wait_for_transfer()
    t = pairs_db.last_transfer(pid, kind="disk")
    assert t["status"] == "done" and t["files_total"] == 1
    assert pairs_db.ondisk_for_pair(pid) == {"0.mkv", "1.mkv", "2.mkv"}
    assert (disk_root / st.pair["slug"] / ".sync-plan").exists()
    assert start(load_overview().get(pid)) == "disk_nothing"


def test_script_on_disk_leaves_out_files_of_another_size(temp_db, disk_root):  # noqa: F811
    from app.apps.pairs.disk_jobs import start

    pid = _pair(temp_db, "A", {"a.mkv": b"a" * 10, "b.mkv": b"b" * 10}, remote=False)
    (temp_db / "tgtA").mkdir()
    st = _scan(pid)
    pairs_db.add_ondisk(pid, ["b.mkv"])                           # b je na jiném disku…
    write_file(disk_root, f"{st.pair['slug']}/b.mkv", b"stara")   # …tady leží jeho stará verze
    assert start(load_overview().get(pid)) == "disk_started"
    wait_for_transfer()
    script = next(disk_root.glob("sync_*.sh")).read_text()
    assert "COPY_COUNT=1\n" in script


def test_auto_refresh_skips_queued_pairs(temp_db, monkeypatch):
    from app.transfer.window import set_refresh_time

    started = []
    monkeypatch.setattr(runner, "start_pair", lambda pid: started.append(pid) or [])
    a, b, c = (_pair(temp_db, n, {"f": b"f"}, remote=False) for n in "ABC")
    pairs_db.set_queued(a, "direct", True)
    pairs_db.set_queued(b, "disk", True)
    set_refresh_time("23:30")
    db.set_setting("auto_refresh_last", "")
    assert scheduler.refresh_tick(now=datetime(2026, 9, 25, 23, 30)) and started == [c]


def test_failed_start_of_all_pairs_is_not_reported_as_success(temp_db, disk_root, monkeypatch):  # noqa: F811
    from app.transfer import disk

    pid = _pair(temp_db, "A", {"a.mkv": b"a" * 100}, remote=False)
    (temp_db / "tgtA").mkdir()
    _scan(pid)
    real = disk.disk_info
    monkeypatch.setattr(disk, "disk_info", lambda: dict(real(), free=10))
    with TestClient(app) as client:
        r = client.post("/prenest-vse-na-disk", follow_redirects=False)
        assert "disk_all_failed" in r.headers["location"]
        page = client.get("/").text
        assert "Přenos na disk selhal" in page and "není dost volného místa" in page


def test_local_writer_never_resumes_past_failed_sync(tmp_path, monkeypatch):
    from app.transfer import targets

    monkeypatch.setattr(targets.LocalWriter, "SYNC_EVERY", 100)
    calls = []

    def fdatasync(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(targets.os, "fdatasync", fdatasync, raising=False)
    t = targets.LocalTarget(str(tmp_path))
    with pytest.raises(OSError):
        with t.open_write("f.part", 0) as f:
            for _ in range(5):
                f.write(b"x" * 100)
            t.finish_write(f)
    assert t.size("f.part") == 100                                # jen část, kterou disk potvrdil
    # chyba dat z minulého běhu se ohlásí až po navázání → ani navázaná část není jistá
    calls[:] = [0]
    with pytest.raises(OSError):
        with t.open_write("f.part", 100) as f:
            for _ in range(3):
                f.write(b"x" * 100)
            t.finish_write(f)
    assert t.size("f.part") == 0


def test_timeout_during_rename_keeps_the_new_file(temp_db, nas2, monkeypatch):
    import paramiko

    pid = _pair(temp_db, "A", {"f.mkv": b"nova verze"})
    write_file(nas2.root, "A/f.mkv", b"stara")
    _scan(pid)
    real, state = paramiko.SFTPClient.posix_rename, {"fail": True}

    def posix_rename(self, old, new):
        real(self, old, new)                                      # server přejmenuje, ale odpověď nedorazí včas
        if state.pop("fail", None):
            raise TimeoutError()

    monkeypatch.setattr(paramiko.SFTPClient, "posix_rename", posix_rename)
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert t["status"] == "done" and t["failed"] == 0
    assert (nas2.root / "A/f.mkv").read_bytes() == b"nova verze"


def test_file_that_always_drops_connection_does_not_block_others(temp_db, nas2, monkeypatch):
    pid = _pair(temp_db, "A", {"a.mkv": b"a" * (4 * MB), "b.mkv": b"b"})
    (nas2.root / "A").mkdir()
    _scan(pid)
    real = SftpServer.drop

    def drop(self):
        real(self)
        self.written, self.drop_after = 0, 2 * MB                 # a.mkv spojení shodí pokaždé znovu

    monkeypatch.setattr(SftpServer, "drop", drop)
    nas2.drop_after = 2 * MB
    monkeypatch.setattr(transfer_module.TransferRunner, "_resume_offset", staticmethod(lambda *a: 0))
    _enqueue(pid)
    wait_for_transfer()
    t = pairs_db.last_transfer(pid)
    assert t["status"] == "done" and t["files_done"] == 1 and t["failed"] == 1
    assert (nas2.root / "A/b.mkv").exists()


def test_manual_start_removes_waiting_pair_from_queue(temp_db, nas2):
    pid = _pair(temp_db, "A", {"a.mkv": b"a"})
    (nas2.root / "A").mkdir()
    _scan(pid)
    pairs_db.set_direct(pid, ["a.mkv"], marked=True)
    pairs_db.set_queued(pid, "direct", True, at=datetime.now() + timedelta(minutes=15))
    with TestClient(app) as client:
        client.post(f"/pary/{pid}/primy-prenos")
    wait_for_transfer()
    assert pairs_db.last_transfer(pid)["status"] == "done" and pairs_db.queue("direct") == []


def test_disk_queue_waits_for_missing_disk(temp_db, disk_root, monkeypatch):  # noqa: F811
    from app.transfer import disk

    pid = _pair(temp_db, "A", {"a.mkv": b"a"}, remote=False)
    (temp_db / "tgtA").mkdir()
    _scan(pid)
    pairs_db.set_disk_queued(pid, True)
    with monkeypatch.context() as mp:
        mp.setattr(disk, "clean_problem", lambda: "disk_not_mounted")
        assert scheduler.disk_tick() is None and [p["id"] for p in pairs_db.disk_queue()] == [pid]
        with TestClient(app) as client:
            assert "čeká na připojení disku" in client.get("/").text
            assert "čeká na připojení disku" in client.get(f"/pary/{pid}").text
    assert scheduler.disk_tick() == pid
    wait_for_transfer()


def _interrupted_disk(pid: int, done: list[str], total: int, size: int = 10) -> None:
    tid = pairs_db.create_transfer(pid, kind="disk", files_total=total, bytes_total=total * size, delete_total=0)
    pairs_db.save_transfer_progress(tid, files_done=len(done), bytes_done=len(done) * size,
                                    results=[["2026-12-27T10:00:00", n, "ok", "", size, 1] for n in done])
    pairs_db.recover_interrupted_transfers()


def test_resumed_disk_batch_does_not_grow(temp_db, disk_root):  # noqa: F811
    pid = _pair(temp_db, "A", {f"{i}.mkv": b"x" * 10 for i in range(6)}, remote=False)
    (temp_db / "tgtA").mkdir()
    st = _scan(pid)
    write_file(disk_root, f"{st.pair['slug']}/0.mkv", b"x" * 10)
    _interrupted_disk(pid, ["0.mkv"], total=3)                    # várka měla 3 soubory, 1 se stihl
    assert scheduler.disk_tick() == pid
    wait_for_transfer()
    assert pairs_db.ondisk_for_pair(pid) == {"0.mkv", "1.mkv", "2.mkv"}
    assert pairs_db.get_pair(pid)["disk_resume"] is None and pairs_db.disk_queue() == []


def test_refresh_during_waiting_forgets_interrupted_batch(temp_db, disk_root):  # noqa: F811
    pid = _pair(temp_db, "A", {f"{i}.mkv": b"x" * 10 for i in range(4)}, remote=False)
    (temp_db / "tgtA").mkdir()
    st = _scan(pid)
    for i in range(3):
        write_file(disk_root, f"{st.pair['slug']}/{i}.mkv", b"x" * 10)
    _interrupted_disk(pid, ["0.mkv", "1.mkv", "2.mkv"], total=4)
    _scan(pid)                                                    # vyprázdní Na disku → plán je zase celý
    assert scheduler.disk_tick() == pid
    wait_for_transfer()
    assert pairs_db.ondisk_for_pair(pid) == {f"{i}.mkv" for i in range(4)}
    assert "COPY_COUNT=4\n" in next(disk_root.glob("sync_*.sh")).read_text()


def test_fully_copied_batch_gets_its_manifest_after_restart(temp_db, disk_root):  # noqa: F811
    pid = _pair(temp_db, "A", {"0.mkv": b"x" * 10, "1.mkv": b"x" * 10}, remote=False)
    (temp_db / "tgtA").mkdir()
    st = _scan(pid)
    for n in ("0.mkv", "1.mkv"):
        write_file(disk_root, f"{st.pair['slug']}/{n}", b"x" * 10)
    _interrupted_disk(pid, ["0.mkv", "1.mkv"], total=2)
    assert scheduler.disk_tick() == pid
    wait_for_transfer()
    assert pairs_db.last_transfer(pid, kind="disk")["status"] == "done"
    assert (disk_root / st.pair["slug"] / ".sync-plan").exists()
    assert "COPY_COUNT=2\n" in next(disk_root.glob("sync_*.sh")).read_text()


def test_window_transfer_is_resumed_by_scheduler_not_queue(temp_db):
    a, b = (_pair(temp_db, n, {"f": b"f"}, remote=False) for n in "AB")
    for pid, by_window in ((a, True), (b, False)):
        pairs_db.set_scheduled(pid, True)                         # b je naplánovaný, ale uživatel ho pustil hned
        pairs_db.create_transfer(pid, files_total=1, bytes_total=1, delete_total=0, scheduled=by_window)
    pairs_db.recover_interrupted_transfers()
    assert [p["id"] for p in pairs_db.queue("direct")] == [b]
    assert pairs_db.last_direct_failure(a) is None                # restart není selhání → okno pokračuje hned
    with TestClient(app) as client:
        assert "selhal" not in client.get("/").text
        assert "Přerušeno restartem" in client.get(f"/pary/{a}").text
