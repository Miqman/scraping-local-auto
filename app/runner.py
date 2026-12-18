"""T07: job runner asyncio in-process. Status DB = sumber kebenaran.
E6 lock per akun (antri), E7 maks paralel (SLA_MAX_PARALLEL, default 2), E3 re-login <=2,
S7 attempt <=3, E4 auth tanpa auto-retry. Browser sync jalan di ThreadPoolExecutor(MAX_PARALLEL).
Job queued berikutnya milik akun sama dijalankan di sesi browser yang sama (tanpa launch/login ulang).
"""
import asyncio
import logging
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from app import browser, crypto, db
from app.errors import CrawlError
from crawlers import get_crawler
from crawlers.base import CrawlContext

log = logging.getLogger("sla.runner")

DEFAULT_PARALLEL = 2
MAX_PARALLEL_LIMIT = 10  # batas aman UI; tiap job 1 Camoufox (~300-600 MB RAM)
ENV_PARALLEL = os.environ.get("SLA_MAX_PARALLEL", "").strip()
MAX_PARALLEL = max(1, int(ENV_PARALLEL)) if ENV_PARALLEL else DEFAULT_PARALLEL
MAX_ATTEMPTS = 3
MAX_RELOGINS = 2


def get_max_parallel() -> int:
    """Batas job/browser bersamaan aktif. Env SLA_MAX_PARALLEL meng-override setting DB."""
    if ENV_PARALLEL:
        return MAX_PARALLEL
    raw = db.get_setting("max_parallel")
    if raw:
        try:
            return max(1, min(MAX_PARALLEL_LIMIT, int(raw)))
        except ValueError:
            pass
    return DEFAULT_PARALLEL


class Runner:
    def __init__(self):
        self._events = {}
        self._executor = ThreadPoolExecutor(max_workers=max(MAX_PARALLEL_LIMIT, MAX_PARALLEL),
                                            thread_name_prefix="job")
        self._futures = {}
        self._task = None
        self._loop = None
        self._stop = False

    # ---------- sinyal fallback "Sudah selesai" ----------
    def resume_event(self, key: int) -> threading.Event:
        return self._events.setdefault(key, threading.Event())

    def signal_resume(self, key: int) -> bool:
        ev = self._events.get(key)
        if ev is None:
            return False
        ev.set()
        return True

    # ---------- siklus hidup ----------
    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._tick_loop())

    async def stop(self):
        self._stop = True
        if self._task:
            self._task.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def _tick_loop(self):
        while not self._stop:
            await asyncio.sleep(0.5)
            try:
                self._dispatch()
            except Exception:
                log.exception("dispatch error")

    def _dispatch(self):
        for jid, (_, fut) in list(self._futures.items()):
            if fut.done():
                self._futures.pop(jid)
                try:
                    fut.result()
                except Exception:
                    log.exception("job %s crashed", jid)
        active = db.active_jobs()
        busy = {j["account_id"] for j in active} | {aid for aid, _ in self._futures.values()}
        slots = get_max_parallel() - max(len(active), len(self._futures))
        for job in db.queued_jobs(busy, slots):
            db.set_job_status(job["id"], "running")
            fut = self._loop.run_in_executor(self._executor, run_job, job["id"], self)
            self._futures[job["id"]] = (job["account_id"], fut)
            log.info("job %s mulai (pos=%s akun=%s)", job["id"], job["pos_code"], job["account_id"])


def _diag_trace(ctx, stage: str, exc: BaseException = None, secret: str = "") -> str:
    """Kumpulkan konteks aman (tahap, URL akhir, traceback singkat utk error tak terduga)."""
    secs = (secret,) if secret else ()
    lines = [f"Tahap: {stage}"]
    if ctx is not None and getattr(ctx, "page", None) is not None:
        try:
            url = getattr(ctx.page, "url", "")
            if url:
                lines.append(f"URL Akhir: {crypto.redact(str(url), secrets=secs)}")
        except Exception:
            pass
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip().splitlines()
        if tb:
            lines.append("Traceback:")
            lines.extend(tb[-20:])
    return crypto.redact("\n".join(lines), secrets=secs)[:4000]


def _extract_code(err: str) -> str:
    if err and err.startswith("[") and "]" in err:
        return err[1:err.index("]")] or "unknown"
    return "unknown"


def _fail_remaining(job_id: int, code: str, message: str, attempts: int = 1,
                    trace: str = "", secret: str = ""):
    secs = (secret,) if secret else ()
    msg = f"[{code}] {crypto.redact(message, secrets=secs)}"
    clean_trace = crypto.redact(trace, secrets=secs)[:4000] if trace else ""
    db.set_job_error(job_id, msg, clean_trace)
    for br in db.get_branches(job_id):
        if br["status"] != "done":
            db.set_branch_status(br["id"], "failed", error=msg,
                                 attempts=max(br["attempts"], attempts),
                                 trace=clean_trace)
    db.refresh_job_status(job_id)


def _login(crawler, ctx, username, password):
    crawler.login(ctx, username, password)
    ctx.check_gate()


def run_job(job_id: int, runner: Runner) -> None:
    job = db.get_job(job_id)
    if job is None:
        return
    db.clear_job_error(job_id)
    account = db.get_account(job["account_id"])
    if account is None:
        _fail_remaining(job_id, "unknown", "Akun merchant sudah dihapus", trace="Tahap: prepare")
        _finalize(job_id)
        return
    try:
        crawler = get_crawler(job["pos_code"])
    except KeyError as exc:
        _fail_remaining(job_id, "unknown", str(exc), trace="Tahap: prepare")
        _finalize(job_id)
        return
    try:
        password = crypto.decrypt(account["password_enc"])
    except Exception as exc:
        _fail_remaining(job_id, "unknown", f"Kredensial tidak bisa didekripsi: {exc}",
                        trace=_diag_trace(None, "prepare", exc))
        _finalize(job_id)
        return

    try:
        with browser.Session(account["id"]) as sess:
            ctx = CrawlContext(sess, runner, job_id, gate_fn=getattr(crawler, "gate_active", None),
                               gate_assist=getattr(crawler, "gate_assist", None))
            login = True
            while job_id is not None:
                job = db.get_job(job_id)
                if job is None:
                    return
                db.clear_job_error(job_id)
                ctx.job_id, ctx.branch_id = job_id, None
                job_id = _run_in_session(crawler, ctx, job, account, password, login)
                login = False
    # gagal di luar _run_in_session (launch browser / antar job): job_id = job yang sedang dipegang
    except browser.BrowserDead as exc:
        _fail_remaining(job_id, "browser", str(exc), trace=_diag_trace(None, "launch", secret=password), secret=password)
        _finalize(job_id)
    except CrawlError as exc:
        _fail_remaining(job_id, exc.code, str(exc), trace=_diag_trace(None, "launch", secret=password), secret=password)
        _finalize(job_id)
    except Exception as exc:
        trace = _diag_trace(None, "launch", exc, secret=password)
        msg = crypto.redact_exc(exc, secrets=(password,))
        log.error("job %s error tak terduga: %s\n%s", job_id, msg, trace)
        _fail_remaining(job_id, "unknown", msg, trace=trace, secret=password)
        _finalize(job_id)


def _run_in_session(crawler, ctx, job, account, password, login: bool):
    """Satu job di sesi browser terbuka. Return id job queued berikutnya milik akun sama
    (sudah diklaim 'running') agar sesi + login dipakai ulang, atau None."""
    job_id = job["id"]
    sess = ctx.session
    can_chain = False
    stage = "login" if login else "list_branches"
    try:
        if login:
            try:
                _login(crawler, ctx, account["username"], password)
            except CrawlError as exc:
                _fail_remaining(job_id, exc.code, str(exc),
                                trace=_diag_trace(ctx, "login", secret=password), secret=password)
                return None
        branches = db.get_branches(job_id)
        if not branches:
            stage = "list_branches"
            # PRD §6: cabang di-fetch otomatis setelah login pertama
            try:
                fetched = crawler.list_branches(ctx)
            except CrawlError as exc:
                _fail_remaining(job_id, exc.code, str(exc),
                                trace=_diag_trace(ctx, "list_branches", secret=password), secret=password)
                return None
            if not fetched:
                _fail_remaining(job_id, "ui_changed", "POS mengembalikan daftar cabang kosong",
                                trace=_diag_trace(ctx, "list_branches", secret=password), secret=password)
                return None
            if len(fetched) > 1:
                db.save_account_branches(account["id"], fetched, default_selected=False)
                db.set_job_status(job_id, "awaiting_branches")
                log.info("job %s menemukan %d cabang — menunggu pilihan user", job_id, len(fetched))
                return None
            db.save_account_branches(account["id"], fetched, default_selected=True)
            db.insert_branches(job_id, fetched)
            branches = db.get_branches(job_id)
        stage = "scrape_branch"
        for br in branches:
            if br["status"] == "done":
                continue  # W3: hasil sukses tidak diulang
            if not sess.alive:
                _fail_remaining(job_id, "browser", "Browser ditutup atau crash di tengah job",
                                trace=_diag_trace(ctx, "scrape_branch", secret=password), secret=password)
                return None
            _run_branch(crawler, ctx, job, br, account["username"], password)
        can_chain = sess.alive
    except browser.BrowserDead as exc:
        _fail_remaining(job_id, "browser", str(exc),
                        trace=_diag_trace(ctx, stage, secret=password), secret=password)
    except CrawlError as exc:
        _fail_remaining(job_id, exc.code, str(exc),
                        trace=_diag_trace(ctx, stage, secret=password), secret=password)
    except Exception as exc:
        trace = _diag_trace(ctx, stage, exc, secret=password)
        msg = crypto.redact_exc(exc, secrets=(password,))
        log.error("job %s error tak terduga: %s\n%s", job_id, msg, trace)
        _fail_remaining(job_id, "unknown", msg, trace=trace, secret=password)
    finally:
        _finalize(job_id)
    if not can_chain or (ctx.runner is not None and ctx.runner._stop):
        return None
    if any((br["error"] or "").startswith("[auth]") for br in db.get_branches(job_id)):
        return None  # E4/S7: gagal auth -> jangan lanjut job berikutnya (cegah lockout)
    nxt = db.claim_next_queued(account["id"], job["pos_code"])
    if nxt:
        log.info("job %s lanjut di sesi browser job %s (akun %s)", nxt, job_id, account["id"])
    return nxt


def _finalize(job_id: int) -> None:
    """Status akhir job dari cabang; cegah zombie; prune job lama bila done; catat alert error."""
    cur_job = db.get_job(job_id)
    if cur_job is None:
        return
    if cur_job["status"] == "awaiting_branches":
        log.info("job %s selesai discovery: awaiting_branches", job_id)
        return
    status = db.refresh_job_status(job_id)
    if status in ("running", "waiting_user"):
        # jaring pengaman: eksekusi berakhir tapi cabang masih aktif -> jangan zombie
        for br in db.get_branches(job_id):
            if br["status"] in db.BRANCH_ACTIVE:
                db.set_branch_status(
                    br["id"], "failed", attempts=max(br["attempts"], 1),
                    error="[interrupted] Job berhenti sebelum cabang selesai; retry untuk melanjutkan.")
        db.refresh_job_status(job_id)
    if db.get_job(job_id)["status"] in db.JOB_ACTIVE and not db.get_branches(job_id):
        db.set_job_status(job_id, "failed")  # gagal sebelum cabang ada: jangan zombie
    final_job = db.get_job(job_id)
    final_status = final_job["status"]
    if final_status == "done":
        pruned = db.prune_superseded_jobs(job_id)
        if pruned:
            log.info("job %s menggantikan %d job lama pada rentang sama", job_id, pruned)
    elif final_status in ("failed", "partial"):
        br_errs = [b["error"] for b in db.get_branches(job_id) if b["error"]]
        first_err = br_errs[0] if br_errs else (final_job["error"] or "[unknown] Job gagal tanpa detail")
        db.record_error_event(
            "scrape", job_id, final_job["pos_code"], final_job["account_label"],
            "scrape_branch" if br_errs else "job", _extract_code(first_err), first_err,
        )
    log.info("job %s selesai: %s", job_id, final_status)


def _run_branch(crawler, ctx, job, br, username, password):
    bid = br["id"]
    ctx.branch_id = bid
    attempts = br["attempts"]
    relogins = 0
    error = None
    trace = ""
    while attempts < MAX_ATTEMPTS:
        attempts += 1
        db.set_branch_status(bid, "running", attempts=attempts, error="", trace="", executing=True)
        try:
            for batch in crawler.scrape_branch(ctx, br["branch_key"], job["date_from"], job["date_to"]):
                db.upsert_transactions(bid, batch)  # commit per batch; dedup per akun lintas job
            count = db.get_branch(bid)["trx_count"]
            db.set_branch_status(bid, "done", trx_count=count, error="", trace="", executing=True)
            return
        except CrawlError as exc:
            error = exc
            trace = _diag_trace(ctx, "scrape_branch", secret=password)
            if exc.code == "auth":
                break  # E4/S7: tanpa auto-retry, cegah lockout
            if exc.code in ("user_timeout", "ui_changed"):
                break  # E1: cabang gagal, job lanjut; ui_changed: lapor developer
            if exc.code == "browser":
                raise browser.BrowserDead(str(exc))
            if exc.code == "network" and relogins < MAX_RELOGINS and attempts < MAX_ATTEMPTS:
                relogins += 1  # E3: sesi putus (IP hotspot berubah) -> auto re-login
                try:
                    _login(crawler, ctx, username, password)
                    continue
                except CrawlError as lexc:
                    error = lexc
                    trace = _diag_trace(ctx, "login", secret=password)
                    break
            if attempts < MAX_ATTEMPTS:
                continue
            break
        except browser.BrowserDead:
            raise
        except Exception as exc:
            wrapped = browser._wrap_pw(exc)
            if isinstance(wrapped, browser.BrowserDead):
                raise wrapped from exc  # E2: driver mati di tengah operasi crawler
            error = CrawlError("unknown", crypto.redact_exc(exc, secrets=(password,)))
            trace = _diag_trace(ctx, "scrape_branch", exc, secret=password)
            break
    db.set_branch_status(
        bid, "failed", attempts=attempts, executing=True,
        error=crypto.redact(error.labeled() if error else "[unknown] Gagal tanpa detail", secrets=(password,)),
        trace=trace,
    )


def _self_check() -> None:
    """Sesi dipakai ulang: 2 job queued akun sama -> 1 launch browser + 1 login; akun lain tak disentuh."""
    import tempfile
    os.environ["SLA_DATA_DIR"] = tempfile.mkdtemp(prefix="sla-runner-")
    db.init()
    stats = {"launch": 0, "login": 0, "scrape": []}

    class FakeSession:
        def __init__(self, account_id):
            self.page, self.alive = object(), True

        def __enter__(self):
            stats["launch"] += 1
            return self

        def __exit__(self, *exc):
            return False

        def check_alive(self):
            pass

    class FakeCrawler:
        def gate_active(self, page, ctx):
            return False

        def login(self, ctx, username, password):
            stats["login"] += 1

        def scrape_branch(self, ctx, key, d1, d2):
            stats["scrape"].append((ctx.job_id, key, d1))
            yield []

    global get_crawler
    real_session, real_get = browser.Session, get_crawler
    browser.Session, get_crawler = FakeSession, (lambda code: FakeCrawler())
    try:
        a1 = db.create_account("demo", "A1", "u1", crypto.encrypt("p"))
        a2 = db.create_account("demo", "A2", "u2", crypto.encrypt("p"))
        j1 = db.create_job(a1, "demo", "2026-12-07", "2026-12-07", [("c1", "C1")])
        j2 = db.create_job(a1, "demo", "2026-12-08", "2026-12-08", [("c1", "C1")])
        j3 = db.create_job(a2, "demo", "2026-12-08", "2026-12-08", [("c1", "C1")])
        db.set_job_status(j1, "running")
        run_job(j1, None)
        assert stats["launch"] == 1 and stats["login"] == 1, stats
        assert [s[0] for s in stats["scrape"]] == [j1, j2], stats
        assert db.get_job(j1)["status"] == "done" and db.get_job(j2)["status"] == "done"
        assert db.get_job(j3)["status"] == "queued"  # akun lain: tetap untuk dispatcher
        assert db.claim_next_queued(a1, "demo") is None
        assert db.claim_next_queued(a2, "demo") == j3 and db.get_job(j3)["status"] == "running"

        # auth error di cabang -> jangan lanjut job queued berikutnya (cegah lockout S7)
        class AuthFailCrawler(FakeCrawler):
            def scrape_branch(self, ctx, key, d1, d2):
                raise CrawlError("auth", "password salah")

        get_crawler = lambda code: AuthFailCrawler()
        j4 = db.create_job(a1, "demo", "2026-12-07", "2026-12-07", [("c1", "C1")])
        j5 = db.create_job(a1, "demo", "2026-12-08", "2026-12-08", [("c1", "C1")])
        db.set_job_status(j4, "running")
        run_job(j4, None)
        assert db.get_job(j4)["status"] == "failed" and db.get_job(j5)["status"] == "queued"

        # 0-cabang gagal login (termasuk redaction literal password) -> jobs.error + error_events tercatat
        a3 = db.create_account("demo", "A3", "u3", crypto.encrypt("RahasiaSuper123"))
        class LoginBoomCrawler(FakeCrawler):
            def login(self, ctx, username, password):
                raise RuntimeError(f"crash with {password}")
        get_crawler = lambda code: LoginBoomCrawler()
        before_ev = db.latest_error_event_id()
        j6 = db.create_job(a3, "demo", "2026-12-08", "2026-12-08", [])
        db.set_job_status(j6, "running")
        run_job(j6, None)
        row6 = db.get_job(j6)
        assert row6["status"] == "failed" and "[unknown]" in (row6["error"] or "")
        assert "RahasiaSuper123" not in (row6["error"] or "") and "RahasiaSuper123" not in (row6["trace"] or "")
        assert "Traceback:" in (row6["trace"] or "")
        evs = db.list_error_events_after(before_ev)
        assert len(evs) == 1 and evs[0]["job_id"] == j6 and evs[0]["kind"] == "scrape"

        # setting DB max_parallel (default, ubah, clamp)
        assert get_max_parallel() == DEFAULT_PARALLEL
        db.set_setting("max_parallel", "5")
        assert get_max_parallel() == 5
        db.set_setting("max_parallel", "99")
        assert get_max_parallel() == MAX_PARALLEL_LIMIT
        db.set_setting("max_parallel", "0")
        assert get_max_parallel() == 1
    finally:
        browser.Session, get_crawler = real_session, real_get
    print("runner self_check ok")


if __name__ == "__main__":
    _self_check()
