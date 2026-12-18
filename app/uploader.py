"""T26: Uploader FTP otomatis — pola app/scheduler.py (tick asyncio), kerja
blocking di ThreadPoolExecutor(1) prefix "ftp" sendiri, TIDAK memakan slot
runner E7. Tick sinkron cepat (operasi DB saja); satu upload aktif per tick.

Backoff gagal: [60,300,900,1800,3600] detik; auth/ftp atau attempts>=5 ->
terminal sampai kirim ulang manual. Error selalu di-redact (crypto.redact).
"""
import asyncio
import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import crypto, db, export, ftp

log = logging.getLogger("sla.uploader")

TICK_S = 15
BACKOFF_S = [60, 300, 900, 1800, 3600]


class Uploader:
    def __init__(self):
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ftp")
        self._future = None
        self._task = None
        self._loop = None
        self._stop = False

    async def start(self):
        self._loop = asyncio.get_running_loop()
        n = db.reset_uploading()
        if n:
            log.info("uploader: %s upload terputus dipulihkan -> pending", n)
        self._task = self._loop.create_task(self._tick_loop())

    async def stop(self):
        self._stop = True
        if self._task:
            self._task.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def _tick_loop(self):
        while not self._stop:
            await asyncio.sleep(TICK_S)
            try:
                self._dispatch()
            except Exception:
                log.exception("uploader tick error")

    def _dispatch(self):
        """Sinkron & cepat (operasi DB saja); dipanggil dari tick asyncio."""
        if self._future is not None:
            if not self._future.done():
                return  # masih ada upload aktif
            fut = self._future  # pola Runner._dispatch: buang future done, log exception
            self._future = None
            try:
                fut.result()
            except Exception:
                log.exception("upload crashed")
        if not db.ftp_configured():
            return
        for jid in db.upload_candidates(db.now()):
            try:
                claimed = db.claim_upload(jid)
            except Exception:
                continue  # job dihapus antara scan dan klaim (FK) -> lewati
            if claimed:
                self._future = self._loop.run_in_executor(self._executor, self._upload_job, jid)
                log.info("upload job %s mulai", jid)
                break  # satu slot (executor 1 thread)

    def _upload_job(self, job_id: int) -> None:
        """Blocking: export -> connect -> upload -> finish. Jalan di thread ftp."""
        job = db.get_job(job_id)
        if job is None:
            # claim sudah membuat baris uploading -> tandai failed agar tidak zombie
            db.finish_upload(job_id, ok=False, error=crypto.redact("[unknown] Job dihapus"),
                             retry_at=None)
            return
        row = db.get_upload(job_id)
        attempts = (row["attempts"] if row else 0) + 1  # termasuk kegagalan ini
        conn = None
        password = ""
        try:
            s = db.get_ftp_settings()
            password = crypto.decrypt(s["password_enc"])
            rdir = ftp.remote_dir(job["pos_code"], job["account_username"])
            with tempfile.TemporaryDirectory(prefix="sla-ftp-") as td:
                if export.is_daily_split(job):
                    files = export.export_job_daily(job_id, Path(td))
                    conn = ftp.connect(s["host"], s["port"], s["username"], password)
                    size = 0
                    for fname, fpath in files:
                        _, fsize = ftp.upload_file(conn, fpath, rdir, fname)
                        size += fsize
                    remote_path = export.ftp_daily_summary_path(rdir, job, len(files))
                else:
                    remote_name = export.ftp_filename(job)
                    path = export.export_job(job_id, dest=Path(td) / remote_name)
                    conn = ftp.connect(s["host"], s["port"], s["username"], password)
                    remote_path, size = ftp.upload_file(conn, path, rdir, remote_name)
            db.finish_upload(job_id, ok=True, remote_path=remote_path, size_bytes=size)
            log.info("upload job %s selesai -> %s (%s bytes)", job_id, remote_path, size)
        except ftp.FtpError as exc:
            self._fail(job_id, exc.code, exc.message, attempts, job=job, secret=password)
        except Exception as exc:
            self._fail(job_id, "unknown", str(exc), attempts, job=job, secret=password)
        finally:
            if conn is not None:
                try:
                    conn.quit()
                except Exception:
                    pass

    def _fail(self, job_id: int, code: str, msg: str, attempts: int, job=None, secret: str = "") -> None:
        """Backoff index attempts-1; auth/ftp atau attempts>=5 -> terminal (retry_at None)."""
        retry_at = None
        if code not in ("auth", "ftp") and attempts < 5:
            delay = BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)]
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        error = crypto.redact(f"[{code}] {msg}", secrets=(secret,) if secret else ())
        db.finish_upload(job_id, ok=False, error=error, retry_at=retry_at)
        if attempts == 1 or retry_at is None:
            j = job or db.get_job(job_id)
            db.record_error_event(
                "ftp", job_id,
                j["pos_code"] if j else "",
                j["account_label"] if j else "",
                "ftp", code, error,
            )
        log.warning("upload job %s gagal: %s (retry_at=%s)", job_id, error, retry_at)


if __name__ == "__main__":
    print("uploader: modul kelas Uploader — wiring di main.py (lifespan start/stop)")
