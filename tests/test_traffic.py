"""Historie přenesených dat (grafy na Přehledu) a přímý přenos celého páru z Přehledu."""
from __future__ import annotations

import json
from datetime import datetime

from fastapi.testclient import TestClient

from app import db
from app.apps.pairs import db as pairs_db
from app.main import app
from app.scan.runner import runner
from app.transfer import traffic
from app.transfer.runner import ActiveTransfer, TransferProgress, transfer_runner
from app.transfer.scheduler import scheduler

from .conftest import wait_for_scans, write_file
from .test_transfer import wait_for_transfer


def _add(hour: str, kind: str, size: int, seconds: float, files: int = 1, pair: int = 1) -> None:
    db.execute(traffic._UPSERT, {"h": hour, "p": pair, "k": kind, "b": size, "s": seconds, "f": files})


def _pair(root, name: str, files: list[str]) -> int:
    for f in files:
        write_file(root, f"src{name}/{f}", f.encode())
    (root / f"tgt{name}").mkdir()
    pid = pairs_db.save_pair(None, {"name": name, "source_host_id": None, "source_path": f"src{name}",
                                    "target_host_id": None, "target_path": f"tgt{name}"})
    runner.start_pair(pid)
    wait_for_scans()
    return pid


def test_chart_sums_days_hours_and_speed(temp_db):
    now = datetime(2026, 12, 27, 14, 30)
    _add("2026-12-26T23", "disk", 600, 6)
    _add("2026-12-27T00", "disk", 300, 1)
    _add("2026-12-27T00", "disk", 100, 1, pair=2)              # jiný pár ve stejné hodině
    _add("2026-12-27T14", "direct", 50, 5)
    _add("2026-11-01T10", "disk", 10**12, 1)                   # mimo 7 dní
    c = traffic.chart("7", now)
    assert len(c["slots"]) == 7 and [s["disk"]["bytes"] for s in c["slots"][-2:]] == [600, 400]
    assert c["slots"][-1]["disk"]["speed"] == 200 and c["slots"][-1]["direct"]["speed"] == 10
    assert c["totals"]["disk"] == {"bytes": 1000, "seconds": 8.0, "files": 3, "speed": 125.0}
    assert len(c["lines"]["disk"]) == 1 and c["lines"]["direct"] == []      # jeden den = jen bod
    h = traffic.chart("24h", now)
    assert len(h["slots"]) == 24 and h["slots"][-1]["direct"]["bytes"] == 50 and h["slots"][9]["disk"]["bytes"] == 400
    assert traffic.chart("nesmysl", now)["range"] == "30"
    assert traffic.chart("90", now)["totals"]["disk"]["bytes"] == 10**12 + 1000


def test_ticks_are_round():
    assert traffic.ticks(0) == [0.0]
    assert traffic.ticks(740e9) == [0, 200e9, 400e9, 600e9, 800e9]
    assert traffic.ticks(100) == [0, 25, 50, 75, 100]
    for top in (1, 7, 999, 1.01e6, 3.3e12):
        t = traffic.ticks(top)
        assert t[-1] >= top and 3 <= len(t) <= 6


def test_transfer_records_only_sent_data(temp_db):
    from app.apps.pairs.state import load_overview

    pid = _pair(temp_db, "A", ["a.mkv", "bb.mkv"])
    write_file(temp_db, "tgtA/a.mkv", b"a.mkv")                 # po skenu: na cíli už celý → přeskočí se
    pairs_db.set_direct(pid, ["a.mkv", "bb.mkv"], marked=True)
    st = load_overview().get(pid)
    transfer_runner.start(st.pair, st.plan.comparison.direct, st.target.current["id"])
    wait_for_transfer()
    rows = db.query_all("SELECT * FROM traffic")
    assert len(rows) == 1 and rows[0]["kind"] == "direct" and rows[0]["pair_id"] == pid
    assert rows[0]["bytes"] == len("bb.mkv") and rows[0]["files"] == 1 and rows[0]["seconds"] > 0


def test_meter_flushes_periodically_and_survives_db_error(temp_db, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(traffic.time, "monotonic", lambda: clock[0])
    m = traffic.TrafficMeter(1, "disk")
    clock[0] = 30
    m.update(100, 0)
    assert not traffic.has_data()                               # ještě ne minuta
    clock[0] = 61
    with monkeypatch.context() as mp:
        mp.setattr(traffic.db, "execute", lambda *a: (_ for _ in ()).throw(RuntimeError("locked")))
        m.update(200, 1)                                        # chyba zápisu přenos neshodí…
    clock[0] = 70
    m.update(250, 1)
    assert not traffic.has_data()                               # …nezkouší se s každým blokem znovu
    clock[0] = 122
    m.update(300, 1)                                            # …a data se zapíšou za minutu
    clock[0] = 150
    m.update(300, 1)                                            # nic se neposílalo → čas se nepočítá
    clock[0] = 160
    m.update(400, 2, force=True)
    row = db.query_one("SELECT SUM(bytes) AS b, SUM(seconds) AS s, SUM(files) AS f FROM traffic")
    assert (row["b"], row["s"], row["f"]) == (400, 132, 2)


def test_waiting_for_reconnect_is_not_counted_as_transfer_time(temp_db, monkeypatch):
    from app.apps.pairs.state import load_overview
    from app.transfer.targets import LocalTarget

    pid = _pair(temp_db, "A", ["a.mkv", "b.mkv"])
    pairs_db.set_direct(pid, ["a.mkv", "b.mkv"], marked=True)
    real = LocalTarget.open_write

    def open_write(self, rel, offset):
        if "b.mkv" in rel:
            raise OSError("spojení spadlo")
        return real(self, rel, offset)

    monkeypatch.setattr(LocalTarget, "open_write", open_write)    # 2 s + 4 s čekání mezi pokusy
    st = load_overview().get(pid)
    transfer_runner.start(st.pair, st.plan.comparison.direct, st.target.current["id"])
    wait_for_transfer()
    row = db.query_one("SELECT SUM(bytes) AS b, SUM(seconds) AS s FROM traffic")
    assert row["b"] == len("a.mkv") and row["s"] < 1


def test_backfill_from_last_transfers_runs_once(temp_db):
    pid = _pair(temp_db, "A", ["a.mkv"])
    tid = pairs_db.create_transfer(pid, kind="disk", files_total=2, bytes_total=300, delete_total=0)
    pairs_db.finish_transfer(tid, status="done", files_done=2, bytes_done=300, deleted=0, failed=0, error=None, log="",
                             results=[["2026-12-20T10:15:00", "a", "ok", "", 200, 20],
                                      ["2026-12-20T10:20:00", "b", "ok", "", 100, 20],
                                      ["2026-12-20T10:21:00", "c", "skipped", "", 50, None],
                                      ["2026-12-20T10:22:00", "stary", "ok", ""]])
    assert traffic.backfill() == 2 and traffic.backfill() == 0
    rows = db.query_all("SELECT * FROM traffic")
    assert [(r["hour"], r["kind"], r["bytes"], r["seconds"], r["files"]) for r in rows] == \
        [("2026-12-20T10", "disk", 300, 15.0, 2)]


def test_charts_on_overview(temp_db):
    _pair(temp_db, "A", ["a.mkv"])
    with TestClient(app) as client:
        assert 'id="charts"' not in client.get("/").text         # bez dat se karta neukazuje
        now = datetime.now()
        _add(now.strftime("%Y-%m-%dT%H"), "disk", 5 * 10**11, 5000, files=12)
        page = client.get("/").text
        assert 'id="charts"' in page and "500 GB" in page and "12 souborů · průměrně 100 MB/s" in page
        assert "charts-body" not in client.get("/", headers={"HX-Request": "true"}).text
        part = client.get("/grafy?obdobi=24h", headers={"HX-Request": "true"}).text
        assert "po hodinách" in part and "<html" not in part
        assert "po hodinách" in client.get("/").text              # volba se pamatuje
        assert client.get("/grafy", follow_redirects=False).headers["location"] == "/"


def test_direct_transfer_of_one_pair_from_overview(temp_db):
    a, b = _pair(temp_db, "A", ["a.mkv", "a2.mkv"]), _pair(temp_db, "B", ["b.mkv"])
    pairs_db.set_on_disk(a, False)                                # nezahrnutý do hromadného přenosu jde přesto
    with TestClient(app) as client:
        page = client.get("/").text
        assert f'action="/pary/{a}/prenest-primo"' in page and "nahrát 2 soubory" in page
        r = client.post(f"/pary/{a}/prenest-primo", follow_redirects=False)
        assert r.headers["location"] == "/?msg=direct_started"
        wait_for_transfer()
        assert (temp_db / "tgtA/a.mkv").exists() and (temp_db / "tgtA/a2.mkv").exists()
        assert not (temp_db / "tgtB/b.mkv").exists()
        assert "direct_not_ready" in client.post(f"/pary/{a}/prenest-primo", follow_redirects=False).headers["location"]

        transfer_runner._active[999] = ActiveTransfer(1, 999, TransferProgress())    # jiný přímý přenos běží
        try:
            assert "Zařadit do fronty" in client.get("/").text
            r = client.post(f"/pary/{b}/prenest-primo", follow_redirects=False)
            assert "direct_queued" in r.headers["location"]
            assert "Ve frontě (1.)" in client.get("/").text
        finally:
            transfer_runner._active.pop(999, None)
        assert scheduler.direct_tick() == b
        wait_for_transfer()
        assert (temp_db / "tgtB/b.mkv").exists()
        assert client.post("/pary/12345/prenest-primo", follow_redirects=False).headers["location"] == "/?msg=no_plan"
