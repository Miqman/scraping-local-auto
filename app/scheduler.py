"""Scheduler interval menit per akun — hanya berjalan saat aplikasi terbuka.

Tiap akun punya `interval_minutes` (min 1). Tick tiap TICK_S detik memeriksa
jadwal enabled yang jatuh tempo: now >= last_run_at + interval. Catch-up:
app dibuka setelah lewat -> langsung due sekali; tanpa backfill hari-hari
sebelumnya saat app tertutup. Job `queued` dibuat terpisah PER 1 TANGGAL:
kemarin (`yesterday..yesterday`) dan hari ini (`today..today`) agar tiap file
Excel & upload FTP terpisah per hari (khusus discovery pertama saat cabang
belum dikenal: 1 job hari ini saja agar tidak mendobel `awaiting_branches`).
Setiap job terjadwal otomatis mengaktifkan `auto_upload` bila FTP terkonfigurasi.
Cabang job diambil dari pilihan cabang akun (`account_branches.selected=1`,
fallback `last_job_branches` untuk akun lama; kosong -> auto-fetch saat job pertama).
Runner mengambil job queued seperti biasa — batas E6/E7 tetap berlaku (job kedua
untuk akun sama antri sampai job pertama selesai). Override manual = Job Baru.

Pengaman:
- A: akun sedang punya job aktif -> skip tanpa menandai (jangan menumpuk antrian).
- B: rentang = per 1 tanggal (kemarin & hari ini terpisah, tidak terkunci job manual).
- C: job terbaru gagal auth -> skip tanpa menandai + warning; berhenti sampai
  job di-retry/manual (cegah lockout akun).
- D: purge job lama sekali per ganti hari.
- E: akun sedang menunggu pilihan cabang (`awaiting_branches`) atau punya katalog
  cabang tanpa satu pun yang dipilih -> tahan jadwal sampai user memilih cabang.

At-most-once: `last_run_at` ditandai SEBELUM job dibuat.
"""
import asyncio
import logging
from datetime import date, datetime, timedelta

import crawlers
from . import db

log = logging.getLogger("sla.scheduler")

TICK_S = 10
MIN_INTERVAL = 1


def due(now: datetime, interval_minutes: int, last_run_at) -> bool:
    """Jatuh tempo bila belum pernah jalan, atau now >= last_run_at + interval menit."""
    if last_run_at is None:
        return True
    return now >= datetime.fromisoformat(last_run_at) + timedelta(minutes=interval_minutes)


class Scheduler:
    def __init__(self):
        self._task = None
        self._stop = False
        self._last_purge_date = None

    async def start(self):
        self._task = asyncio.get_running_loop().create_task(self._tick_loop())

    async def stop(self):
        self._stop = True
        if self._task:
            self._task.cancel()

    async def _tick_loop(self):
        while not self._stop:
            await asyncio.sleep(TICK_S)
            try:
                self.run_due()
            except Exception:
                log.exception("scheduler tick error")

    def run_due(self, now: datetime = None) -> int:
        """Sinkron & cepat (operasi DB saja); dipanggil dari tick asyncio."""
        now = now or datetime.now()
        today = now.date().isoformat()
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%S")
        if self._last_purge_date != today:  # saran D: purge sekali per ganti hari
            db.purge_old_jobs()
            self._last_purge_date = today
        n = 0
        for s in db.list_schedules():
            if not s["enabled"] or not due(now, s["interval_minutes"], s["last_run_at"]):
                continue
            aid = s["account_id"]
            if db.account_busy(aid):  # saran A: jangan menumpuk antrian
                continue
            if db.last_job_auth_failed(aid):  # saran C: cegah lockout
                log.warning("scheduler: job terakhir akun %s (%s) gagal auth — jadwal ditahan sampai retry/manual",
                            aid, s["label"])
                continue
            if db.awaiting_branches_job_id(aid):  # saran E: tunggu user pilih cabang
                continue
            selected = db.selected_branches(aid)
            if selected:
                branches = selected
            elif db.list_account_branches(aid):
                log.warning("scheduler: akun %s (%s) belum punya cabang terpilih — atur cabang di Jadwal Otomatis",
                            aid, s["label"])
                continue
            else:
                branches = db.last_job_branches(aid)  # fallback akun lama; [] = auto-fetch saat job pertama
            meta = crawlers.BY_CODE.get(s["pos_code"])
            db.mark_schedule_run(aid, now_iso)  # at-most-once: tandai dulu
            if meta is None or not meta.available:
                log.warning("scheduler: crawler %s belum tersedia — akun %s (%s) dilewati",
                            s["pos_code"], aid, s["label"])
                continue
            # Jadwal otomatis: 1 job per 1 tanggal (kemarin lalu hari ini) agar file Excel
            # & upload FTP terpisah per hari. Discovery pertama (branches kosong) cukup 1 job
            # (hari ini) supaya tidak membuat 2 job awaiting_branches duplikat.
            dates = [yesterday, today] if branches else [today]
            auto_ftp = bool(db.ftp_configured())
            for d in dates:
                job_id = db.create_job(aid, s["pos_code"], d, d, branches,
                                       auto_upload=auto_ftp)
                n += 1
                log.info("scheduler: job %s dibuat (akun %s %s, tanggal %s, auto_ftp=%s)",
                         job_id, aid, s["label"], d, auto_ftp)
        return n


def _self_check() -> None:
    from types import SimpleNamespace

    assert MIN_INTERVAL == 1 and TICK_S == 10
    t0 = datetime(2026, 11, 23, 8, 0, 0)
    last = "2026-11-23T07:00:00"
    # due(): interval 1 & 60 — belum / tepat / lewat, last None, catch-up
    assert due(t0, 1, None) is True
    assert due(t0, 60, None) is True
    assert due(datetime(2026, 11, 23, 7, 0, 59), 1, last) is False
    assert due(datetime(2026, 11, 23, 7, 1, 0), 1, last) is True
    assert due(datetime(2026, 11, 23, 7, 59, 59), 60, last) is False
    assert due(datetime(2026, 11, 23, 8, 0, 0), 60, last) is True
    assert due(t0, 60, last) is True  # lewat
    assert due(t0, 60, "2026-11-22T23:00:00") is True  # catch-up setelah app tutup

    class FakeDB:
        def __init__(self, rows, busy=(), auth=(), awaiting=(), selected=None,
                     catalog=None, branches=None, ftp_ok=True):
            self.rows, self.busy, self.auth = rows, set(busy), set(auth)
            self.awaiting = set(awaiting)
            self.selected = selected or {}
            self.catalog = catalog or {}
            self.branches = branches or {}
            self.ftp_ok = ftp_ok
            self.events, self.purges = [], 0

        def list_schedules(self):
            return self.rows

        def account_busy(self, aid):
            return aid in self.busy

        def last_job_auth_failed(self, aid):
            return aid in self.auth

        def awaiting_branches_job_id(self, aid):
            return 99 if aid in self.awaiting else None

        def selected_branches(self, aid):
            return self.selected.get(aid, [])

        def list_account_branches(self, aid):
            return self.catalog.get(aid, self.selected.get(aid, []))

        def last_job_branches(self, aid):
            return self.branches.get(aid, [])

        def ftp_configured(self):
            return self.ftp_ok

        def mark_schedule_run(self, aid, ts):
            self.events.append(("mark", aid, ts))

        def create_job(self, aid, pos, d1, d2, branches, auto_upload=False):
            self.events.append(("job", aid, pos, d1, d2, branches, auto_upload))
            return len(self.events)

        def purge_old_jobs(self):
            self.purges += 1
            return 0

    def row(aid=1, **kw):
        r = dict(account_id=aid, label="Toko", pos_code="demo", enabled=1,
                 interval_minutes=60, last_run_at=None, ftp_auto=0)
        r.update(kw)
        return r

    global db
    real_db, real_by_code = db, crawlers.BY_CODE
    crawlers.BY_CODE = {"demo": SimpleNamespace(available=True)}
    try:
        # due + tersedia, belum ada cabang (discovery pertama): 1 job hari ini saja (cegah dobel awaiting)
        fake = FakeDB([row()], ftp_ok=True)
        db = fake
        sched = Scheduler()
        assert sched.run_due(t0) == 1
        assert fake.events == [("mark", 1, "2026-11-23T08:00:00"),
                               ("job", 1, "demo", "2026-11-23", "2026-11-23", [], True)]
        assert fake.purges == 1
        # sudah punya cabang terpilih -> 2 job terpisah per 1 tanggal (kemarin lalu hari ini) + auto FTP
        fake = FakeDB([row(ftp_auto=0)], selected={1: [("outlet-01", "Outlet 01")]}, ftp_ok=True)
        db = fake
        assert Scheduler().run_due(t0 + timedelta(days=1)) == 2
        assert fake.events == [
            ("mark", 1, "2026-11-24T08:00:00"),
            ("job", 1, "demo", "2026-11-23", "2026-11-23", [("outlet-01", "Outlet 01")], True),
            ("job", 1, "demo", "2026-11-24", "2026-11-24", [("outlet-01", "Outlet 01")], True),
        ]
        # FTP belum terkonfigurasi -> auto_upload=False (hindari backlog saat FTP baru diset nanti)
        fake = FakeDB([row()], selected={1: [("c1", "C1"), ("c2", "C2")]},
                      branches={1: [("c1", "C1")]}, ftp_ok=False)
        db = fake
        assert Scheduler().run_due(t0) == 2
        assert fake.events[1:] == [
            ("job", 1, "demo", "2026-11-22", "2026-11-22", [("c1", "C1"), ("c2", "C2")], False),
            ("job", 1, "demo", "2026-11-23", "2026-11-23", [("c1", "C1"), ("c2", "C2")], False),
        ]
        # fallback akun lama (belum ada account_branches) -> pakai last_job_branches, 2 job per tanggal
        fake = FakeDB([row()], branches={1: [("outlet-01", "Outlet 01")]}, ftp_ok=True)
        db = fake
        assert Scheduler().run_due(t0) == 2
        assert fake.events[1:] == [
            ("job", 1, "demo", "2026-11-22", "2026-11-22", [("outlet-01", "Outlet 01")], True),
            ("job", 1, "demo", "2026-11-23", "2026-11-23", [("outlet-01", "Outlet 01")], True),
        ]
        # katalog sudah ada tapi belum ada yang dipilih -> tahan tanpa mark
        fake = FakeDB([row()], catalog={1: [("c1", "C1"), ("c2", "C2")]})
        db = fake
        assert Scheduler().run_due(t0) == 0 and fake.events == []
        # saran E: awaiting_branches -> tahan tanpa mark
        fake = FakeDB([row()], awaiting=(1,))
        db = fake
        assert Scheduler().run_due(t0) == 0 and fake.events == []
        # belum due / nonaktif -> tidak ada aksi
        fake = FakeDB([row(last_run_at="2026-11-23T07:30:00"), row(aid=2, enabled=0)])
        db = fake
        assert Scheduler().run_due(t0) == 0 and fake.events == []
        # saran A: busy -> skip tanpa mark
        fake = FakeDB([row()], busy=(1,))
        db = fake
        assert Scheduler().run_due(t0) == 0 and fake.events == []
        # saran C: auth failed -> skip tanpa mark
        fake = FakeDB([row()], auth=(1,))
        db = fake
        assert Scheduler().run_due(t0) == 0 and fake.events == []
        # crawler tak tersedia -> tetap ditandai (tak coba ulang tiap tick)
        fake = FakeDB([row(pos_code="belum_ada")])
        db = fake
        assert Scheduler().run_due(t0) == 0
        assert fake.events == [("mark", 1, "2026-11-23T08:00:00")]
        # saran D: purge sekali per hari
        fake = FakeDB([])
        db = fake
        sched = Scheduler()
        sched.run_due(t0)
        sched.run_due(t0 + timedelta(seconds=10))
        assert fake.purges == 1
        sched.run_due(t0 + timedelta(days=1))
        assert fake.purges == 2
    finally:
        db, crawlers.BY_CODE = real_db, real_by_code
    print("scheduler self_check ok")


if __name__ == "__main__":
    _self_check()
