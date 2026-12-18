"""FastAPI app: 4 halaman (PRD §7) + partials htmx + Demo POS lokal.
Bind hanya 127.0.0.1 (S1). Status live via polling 2 detik; DB = sumber kebenaran.
"""
import logging
import platform
import shutil
import sys
import tempfile
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

import crawlers
from . import browser, crypto, db, demo_pos, export, ftp, plugins, security
from .paths import STATIC_DIR, TEMPLATES_DIR, log_path, profile_dir
from .runner import ENV_PARALLEL, MAX_ATTEMPTS, MAX_PARALLEL_LIMIT, Runner, get_max_parallel
from .scheduler import MIN_INTERVAL, Scheduler
from .uploader import Uploader

log = logging.getLogger("sla")
runner = Runner()
scheduler = Scheduler()
uploader = Uploader()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["pos_registry"] = crawlers.REGISTRY
templates.env.globals["app_version"] = "v0.2.3"


def _local_dt(iso: str) -> str:
    """Timestamp DB (UTC '...Z' atau lokal tanpa zona) -> waktu lokal mesin, 'YYYY-MM-DD HH:MM:SS'."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso).replace("T", " ").replace("Z", "")
    if dt.tzinfo is not None:
        dt = dt.astimezone()  # UTC -> zona waktu lokal mesin operator
    return dt.strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["local_dt"] = _local_dt
templates.env.filters["redact"] = crypto.redact  # S2: error tampil tersanitasi

JOB_LABEL = {"queued": "Antri", "running": "Berjalan", "waiting_user": "Menunggu User",
             "awaiting_branches": "Pilih Cabang", "done": "Selesai", "partial": "Parsial",
             "failed": "Gagal"}
BRANCH_LABEL = {"pending": "Antri", "running": "Berjalan", "waiting_user": "Menunggu User",
                "done": "Selesai", "failed": "Gagal"}
templates.env.globals["job_label"] = JOB_LABEL
templates.env.globals["branch_label"] = BRANCH_LABEL


def _seed_demo():
    """Buka aplikasi sudah terisi: akun demo + 3 riwayat job Demo POS (data generator sama)."""
    if db.list_accounts():
        return
    aid = db.create_account("demo", "Merchant Demo", demo_pos.DEMO_USERNAME,
                            crypto.encrypt(demo_pos.DEMO_PASSWORD))
    today = date.today()

    def mk(days_ago, dfrom, dto, specs):
        created = (today - timedelta(days=days_ago)).strftime("%Y-%m-%dT08:00:00Z")
        jid = db.create_job(aid, "demo", dfrom.isoformat(), dto.isoformat(),
                            [(k, demo_pos.BRANCH_NAMES[k]) for k, _, _, _ in specs])
        branches = db.get_branches(jid)
        for br, (key, status, attempts, err) in zip(branches, specs):
            if status == "done":
                rows = []
                cur = dfrom
                while cur <= dto:
                    rows.extend(demo_pos.gen_rows(key, cur.isoformat()))
                    cur += timedelta(days=1)
                db.upsert_transactions(br["id"], rows)
            db.set_branch_status(br["id"], status, attempts=attempts, error=err,
                                 trx_count=db.get_branch(br["id"])["trx_count"])
        db.refresh_job_status(jid)
        with db.conn() as c:
            c.execute("UPDATE jobs SET created_at=?, finished_at=? WHERE id=?",
                      (created, created, jid))

    mk(3, today - timedelta(days=4), today - timedelta(days=3),
       [("demo-pusat", "done", 1, None), ("demo-mall", "done", 1, None)])
    mk(2, today - timedelta(days=2), today - timedelta(days=2),
       [("demo-pusat", "done", 1, None),
        ("demo-bandara", "failed", 3, "[network] Server POS membalas HTTP 500 (gangguan sesaat)")])
    mk(1, today - timedelta(days=1), today - timedelta(days=1),
       [("demo-pusat", "failed", 1, "[auth] Kredensial ditolak POS — perbarui password di Akun Merchant")])
    log.info("seed demo: akun + 3 job riwayat")


class _RedactingFormatter(logging.Formatter):
    def format(self, record):
        return crypto.redact(super().format(record))


def _setup_file_logging() -> None:
    """Log runtime rolling ke data/app.log (2MB x 2, redacted) agar crash di exe terekam."""
    root = logging.getLogger()
    if any(getattr(h, "_sla_file", False) for h in root.handlers):
        return
    try:
        fh = RotatingFileHandler(log_path(), maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
        fh.setFormatter(_RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        fh._sla_file = True
        root.addHandler(fh)
    except OSError:
        log.warning("tidak bisa membuka file log %s", log_path())


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _setup_file_logging()
    db.init()
    n = db.recover_interrupted()
    if n:
        log.info("recovery E5: %d job aktif ditandai failed [interrupted]", n)
    p = db.purge_old_jobs()
    if p:
        log.info("retensi E18: %d job >%d hari dihapus", p, db.RETENTION_DAYS)
    freed = browser.trim_all_profiles()
    if freed >= 1024 * 1024:
        log.info("profil browser: %.1f MB cache/ekstensi dibersihkan", freed / (1024 * 1024))
    _seed_demo()
    plugins.load_all()  # POS import (data/plugins) aktif lagi tanpa update aplikasi
    await runner.start()
    await scheduler.start()
    await uploader.start()
    yield
    await scheduler.stop()
    await uploader.stop()
    await runner.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(security.SecurityMiddleware)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(demo_pos.router)


def render(request: Request, name: str, status_code: int = 200, headers: dict = None, **kw):
    base = {"csrf": security.csrf_token(request), "keyfile_warning": crypto.using_keyfile}
    base.update(kw)
    return templates.TemplateResponse(request, name, base, status_code=status_code, headers=headers)


def hx_trigger(response_headers: dict, payload: dict):
    import json
    response_headers["HX-Trigger"] = json.dumps(payload)


# ================= Dashboard =================

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    return render(request, "dashboard.html", stats=db.job_stats(),
                  jobs=db.list_jobs(), active_page="dashboard",
                  filters={"q": "", "status": "", "pos": "", "date_from": "",
                           "date_to": "", "sort": "id", "dir": "desc", "view": "latest"})


@app.get("/partials/stats", response_class=HTMLResponse)
def stats_partial(request: Request):
    view = request.query_params.get("view", "latest")
    return render(request, "_stats.html", stats=db.job_stats(latest=view != "all"), view=view)


@app.get("/partials/jobs", response_class=HTMLResponse)
def jobs_partial(request: Request):
    p = request.query_params
    jobs = db.list_jobs(q=p.get("q", ""), status=p.get("status", ""), pos=p.get("pos", ""),
                        date_from=p.get("date_from", ""), date_to=p.get("date_to", ""),
                        sort=p.get("sort", "id"), direction=p.get("dir", "desc"),
                        page=int(p.get("page", "1") or 1),
                        latest=p.get("view", "latest") != "all")
    return render(request, "_jobs_table.html", jobs=jobs,
                  filters={"q": p.get("q", ""), "status": p.get("status", ""),
                           "pos": p.get("pos", ""), "date_from": p.get("date_from", ""),
                           "date_to": p.get("date_to", ""), "sort": p.get("sort", "id"),
                           "dir": p.get("dir", "desc"), "view": p.get("view", "latest")})


# ================= Job Baru =================

def _job_form_ctx(request: Request, **kw):
    form = kw.get("form") or {}
    all_accounts = db.list_accounts()
    sel_acc = int(form.get("account_id") or 0)
    account = db.get_account(sel_acc) if sel_acc else None
    if account is not None:
        selected_pos = account["pos_code"]
    else:
        # default: POS available pertama yang punya akun (bukan selalu demo)
        owned = {a["pos_code"] for a in all_accounts}
        selected_pos = next((p.code for p in crawlers.REGISTRY if p.available and p.code in owned), "")
        if not selected_pos:
            selected_pos = next((p.code for p in crawlers.REGISTRY if p.available), "")
    if sel_acc:
        rng = db.last_job_range(sel_acc)
        default_from, default_to = rng if rng else (date.today().isoformat(), date.today().isoformat())
    else:
        default_from = default_to = (date.today() - timedelta(days=1)).isoformat()
    base = {"pos_list": crawlers.REGISTRY,
            "accounts": [a for a in all_accounts if a["pos_code"] == selected_pos],
            "selected_pos": selected_pos, "selected_account_id": sel_acc,
            "known": db.known_branches(sel_acc) if sel_acc else [],
            "default_from": default_from, "default_to": default_to,
            "ftp_configured": db.ftp_configured(),
            "ftp_auto_default": bool(account["ftp_auto"]) if account is not None else False,
            "ftp_remote_dir": ftp.remote_dir(selected_pos, account["username"]) if account is not None else "",
            "active_page": "new-job"}
    base.update(kw)
    return base


@app.get("/jobs/new", response_class=HTMLResponse)
def job_new(request: Request):
    return render(request, "job_new.html", **_job_form_ctx(request))


@app.get("/partials/ftp-auto", response_class=HTMLResponse)
def ftp_auto_partial(request: Request, account_id: int = 0):
    """Checkbox kirim FTP utk akun terpilih — di-refresh saat akun berubah (pola branch-candidates)."""
    account = db.get_account(account_id) if account_id else None
    return render(request, "_ftp_auto.html",
                  ftp_configured=db.ftp_configured(),
                  ftp_auto_default=bool(account["ftp_auto"]) if account is not None else False,
                  ftp_remote_dir=ftp.remote_dir(account["pos_code"], account["username"])
                  if account is not None else "")


@app.get("/partials/account-options", response_class=HTMLResponse)
def account_options(request: Request, pos: str = ""):
    accounts = [a for a in db.list_accounts() if a["pos_code"] == pos]
    return render(request, "_account_options.html", accounts=accounts)


@app.get("/partials/branch-candidates", response_class=HTMLResponse)
def branch_candidates(request: Request, account_id: int = 0):
    known = db.known_branches(account_id) if account_id else []
    return render(request, "_branch_candidates.html", known=known, account_id=account_id)


@app.get("/partials/job-dates")
def job_dates(request: Request, account_id: int = 0):
    """Rentang default utk akun: sambung job terakhir (date_to+1 .. hari ini); belum ada job = kemarin."""
    today = date.today()
    rng = db.last_job_range(account_id) if account_id else None
    if rng:
        d_from = min((date.fromisoformat(rng[1]) + timedelta(days=1)).isoformat(), today.isoformat())
    else:
        d_from = (today - timedelta(days=1)).isoformat()
    return JSONResponse({"date_from": d_from, "date_to": today.isoformat(),
                         "last_from": rng[0] if rng else None, "last_to": rng[1] if rng else None})


def _parse_branch_pairs(raw_branches) -> list:
    out = []
    for raw in raw_branches:
        if "|" in str(raw):
            k, n = str(raw).split("|", 1)
            if k.strip():
                out.append((k.strip(), n.strip() or k.strip()))
    return out


@app.post("/jobs", response_class=HTMLResponse)
async def create_job(request: Request):
    form = await request.form()
    try:
        account_id = int(form.get("account_id") or 0)
    except (TypeError, ValueError):
        account_id = 0
    date_from = str(form.get("date_from", ""))
    date_to = str(form.get("date_to", ""))
    raw_branches = form.getlist("branches")
    auto_upload = form.get("auto_upload") == "1"
    split_daily = form.get("split_daily") == "1"
    account = db.get_account(account_id)
    error = None
    if account is None:
        error = "Pilih akun merchant dulu."
    elif not getattr(crawlers.BY_CODE.get(account["pos_code"]), "available", False):
        error = f"Crawler {account['pos_code']} belum tersedia (M1)."
    else:
        try:
            a, b = date.fromisoformat(date_from), date.fromisoformat(date_to)
            if b < a:
                error = "Tanggal akhir sebelum tanggal awal."
            elif (b - a).days > 366:
                error = "Rentang maksimal 1 tahun per job."
        except ValueError:
            error = "Rentang tanggal tidak valid."
    if error:
        form_state = {"account_id": account_id, "date_from": date_from,
                      "date_to": date_to, "branches": raw_branches,
                      "auto_upload": "1" if auto_upload else "",
                      "split_daily": "1" if split_daily else "0"}
        return render(request, "_job_form.html", status_code=422,
                      error=error, **_job_form_ctx(request, form=form_state))
    branches = _parse_branch_pairs(raw_branches)
    if branches:
        # Inisialisasi katalog jika akun belum punya; jika sudah ada, jangan timpa selected jadwal
        db.save_account_branches(account_id, branches, default_selected=not db.list_account_branches(account_id))
    job_id = db.create_job(account_id, account["pos_code"], date_from, date_to, branches,
                           auto_upload=auto_upload, split_daily=split_daily)
    resp = PlainTextResponse("", status_code=200)
    resp.headers["HX-Redirect"] = f"/jobs/{job_id}"
    return resp


# ================= Detail Job =================

def _live_ctx(request: Request, job_id: int, preview_page: int = 1):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job tidak ditemukan")
    branches = db.get_branches(job_id)
    done_count = sum(1 for b in branches if b["status"] == "done")
    failed_retryable = [b for b in branches if b["status"] == "failed" and b["attempts"] < MAX_ATTEMPTS]
    waiting = [b for b in branches if b["status"] == "waiting_user"]
    return {"job": job, "branches": branches, "done_count": done_count,
            "failed_retryable": failed_retryable, "waiting_branches": waiting,
            "can_retry_job": job["status"] == "failed" and (bool(failed_retryable) or not branches),
            "job_waiting": job["status"] == "waiting_user" and not waiting,
            "preview": db.preview_transactions(job_id, page=preview_page),
            "trx_total": db.count_transactions(job_id),
            "account_branches": db.list_account_branches(job["account_id"]) if job["status"] == "awaiting_branches" else [],
            "active": job["status"] in ("queued", "running", "waiting_user"),
            "upload": db.get_upload(job_id),
            "ftp_configured": db.ftp_configured(),
            "ftp_remote_dir": ftp.remote_dir(job["pos_code"], job["account_username"]),
            "is_daily_zip": export.is_daily_split(job),
            "daily_count": len(export.iter_dates(job["date_from"], job["date_to"])),
            "active_page": "dashboard"}


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int):
    return render(request, "job_detail.html", **_live_ctx(request, job_id))


@app.get("/partials/jobs/{job_id}", response_class=HTMLResponse)
def job_live_partial(request: Request, job_id: int, preview_page: int = 1):
    return render(request, "_job_live.html", **_live_ctx(request, job_id, preview_page))


@app.post("/jobs/{job_id}/select-branches", response_class=HTMLResponse)
async def select_job_branches(request: Request, job_id: int):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job tidak ditemukan")
    form = await request.form()
    branches = _parse_branch_pairs(form.getlist("branches"))
    save_default = form.get("save_default") == "1"
    headers = {}
    if not branches:
        hx_trigger(headers, {"toast": {"msg": "Pilih minimal satu cabang untuk ditarik", "kind": "error"}})
        return render(request, "_job_live.html", status_code=422, headers=headers, **_live_ctx(request, job_id))
    if not db.confirm_job_branches(job_id, branches, save_default=save_default):
        hx_trigger(headers, {"toast": {"msg": "Job tidak sedang menunggu pilihan cabang", "kind": "error"}})
        return render(request, "_job_live.html", status_code=422, headers=headers, **_live_ctx(request, job_id))
    hx_trigger(headers, {"toast": {"msg": f"{len(branches)} cabang dipilih — job masuk antrian", "kind": "success"}})
    return render(request, "_job_live.html", headers=headers, **_live_ctx(request, job_id))


@app.post("/jobs/{job_id}/resume")
def resume_job(request: Request, job_id: int):
    ok = runner.signal_resume(-job_id)
    headers = {}
    hx_trigger(headers, {"toast": {"msg": "Lanjut — menunggu konfirmasi halaman POS" if ok
                                   else "Tidak ada gate yang menunggu di job ini",
                                   "kind": "info" if ok else "error"}})
    return PlainTextResponse("", status_code=204, headers=headers)


@app.post("/jobs/{job_id}/branches/{branch_id}/resume")
def resume_branch(request: Request, job_id: int, branch_id: int):
    ok = runner.signal_resume(branch_id)
    headers = {}
    hx_trigger(headers, {"toast": {"msg": "Lanjut — menunggu konfirmasi halaman POS" if ok
                                   else "Cabang ini tidak sedang menunggu user",
                                   "kind": "info" if ok else "error"}})
    return PlainTextResponse("", status_code=204, headers=headers)


def _retry_branches(job_id: int, branch_ids: list) -> int:
    n = 0
    for bid in branch_ids:
        br = db.get_branch(bid)
        if br is None or br["job_id"] != job_id:
            continue
        if br["status"] != "failed" or br["attempts"] >= MAX_ATTEMPTS:
            continue
        db.set_branch_status(bid, "pending", error="")
        n += 1
    if n:
        db.set_job_status(job_id, "queued")
    return n


@app.post("/jobs/{job_id}/retry-all", response_class=HTMLResponse)
def retry_all(request: Request, job_id: int):
    branches = db.get_branches(job_id)
    ids = [b["id"] for b in branches if b["status"] == "failed" and b["attempts"] < MAX_ATTEMPTS]
    n = _retry_branches(job_id, ids)
    if not n and not branches and db.get_job(job_id)["status"] == "failed":
        db.set_job_status(job_id, "queued")  # job gagal sebelum cabang sempat di-fetch
        n = 1
    headers = {}
    hx_trigger(headers, {"toast": {"msg": f"{n} cabang dijadwalkan ulang" if n
                                   else "Tidak ada cabang gagal yang bisa di-retry (maks 3 attempt)",
                                   "kind": "success" if n else "error"}})
    return render(request, "_job_live.html", headers=headers, **_live_ctx(request, job_id))


@app.post("/jobs/{job_id}/branches/{branch_id}/retry", response_class=HTMLResponse)
def retry_branch(request: Request, job_id: int, branch_id: int):
    n = _retry_branches(job_id, [branch_id])
    headers = {}
    hx_trigger(headers, {"toast": {"msg": "Cabang dijadwalkan ulang" if n
                                   else "Cabang tidak bisa di-retry (status/maks 3 attempt)",
                                   "kind": "success" if n else "error"}})
    return render(request, "_job_live.html", headers=headers, **_live_ctx(request, job_id))


@app.get("/jobs/{job_id}/export")
def export_excel(request: Request, job_id: int):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job tidak ditemukan")
    branches = db.get_branches(job_id)
    if not any(b["status"] == "done" for b in branches):
        raise HTTPException(409, "Export aktif setelah minimal satu cabang selesai (E12)")
    td = tempfile.mkdtemp(prefix="sla-dl-")
    try:
        if export.is_daily_split(job):
            fname = export.zip_filename(job, branches)
            path = export.export_job_zip(job_id, dest=Path(td) / fname, branches=branches)
            media_type = "application/zip"
        else:
            fname = export.ftp_filename(job, branches)
            path = export.export_job(job_id, dest=Path(td) / fname)
            media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    except Exception:
        shutil.rmtree(td, ignore_errors=True)
        raise
    return FileResponse(
        path, filename=fname,
        media_type=media_type,
        background=BackgroundTask(shutil.rmtree, td, True),
    )


@app.get("/jobs/{job_id}/errors.txt", response_class=PlainTextResponse)
def job_errors(request: Request, job_id: int):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job tidak ditemukan")
    plug = plugins.PLUGINS.get(job["pos_code"])
    if plug:
        src_pos = f"plugin v{plug.get('version') or '?'}" + (" override" if plug.get("override") else "")
    else:
        src_pos = "bawaan"
    mode = "headless" if browser.HEADLESS else "headed"
    ver = templates.env.globals.get("app_version", "")
    lines = [
        "=== Laporan Error · Scraping Lokal Otomatis ===",
        f"Versi App : {ver} ({platform.system()} {platform.release()} · Python {platform.python_version()} · {mode})",
        f"Waktu     : {_local_dt(job['finished_at'] or job['created_at'])}",
        f"Job       : #{job_id:04d} · {job['pos_code']} ({src_pos}) · {job['account_label']}",
        f"Rentang   : {job['date_from']} s/d {job['date_to']} · Status: {job['status']}",
        "",
    ]
    branches = db.get_branches(job_id)
    br_errs = [b for b in branches if b["error"]]
    has_any = False
    job_err = (job["error"] or "").strip() if "error" in job.keys() else ""
    job_trace = (job["trace"] or "").strip() if "trace" in job.keys() else ""
    if job_err and not br_errs:
        has_any = True
        lines.append("[Error Level Job]")
        lines.append(job_err)
        if job_trace:
            lines.append(job_trace)
        lines.append("")
    for br in br_errs:
        has_any = True
        lines.append(f"[Cabang: {br['branch_name']} ({br['branch_key']}) · attempt {br['attempts']}/{MAX_ATTEMPTS}]")
        lines.append(br["error"])
        btrace = (br["trace"] or "").strip() if "trace" in br.keys() else ""
        if btrace:
            lines.append(btrace)
        lines.append("")
    up = db.get_upload(job_id)
    if up is not None and up["error"]:
        has_any = True
        lines.append(f"[Upload FTP · attempt {up['attempts']}/5 · status {up['status']}]")
        lines.append(up["error"])
        lines.append("")
    if not has_any:
        lines.append("Tidak ada error tercatat.")
    return PlainTextResponse(crypto.redact("\n".join(lines)))


@app.get("/api/error-alerts")
def api_error_alerts(after_id: Optional[int] = None):
    """Polling ringan untuk popup notifikasi error pojok kanan bawah."""
    if after_id is None:
        return JSONResponse({"latest_id": db.latest_error_event_id(), "events": []})
    rows = db.list_error_events_after(after_id, limit=5)
    events = [{
        "id": r["id"],
        "kind": r["kind"],
        "job_id": r["job_id"],
        "pos_code": r["pos_code"],
        "account_label": r["account_label"],
        "stage": r["stage"],
        "code": r["code"],
        "summary": crypto.redact(r["summary"]),
        "created_at": _local_dt(r["created_at"]),
        "copy_url": f"/jobs/{r['job_id']}/errors.txt" if r["job_id"] else "/settings/app-log",
        "detail_url": f"/jobs/{r['job_id']}" if r["job_id"] else "/settings",
    } for r in rows]
    latest = rows[-1]["id"] if rows else int(after_id)
    return JSONResponse({"latest_id": latest, "events": events})


@app.get("/jobs/{job_id}/delete-confirm", response_class=HTMLResponse)
def delete_job_confirm(request: Request, job_id: int):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404)
    return render(request, "_delete_job_modal.html", job=job)


@app.post("/jobs/{job_id}/delete")
def delete_job(request: Request, job_id: int):
    db.delete_job(job_id)  # CASCADE branches + transactions
    resp = PlainTextResponse("", status_code=200)
    resp.headers["HX-Redirect"] = "/"
    return resp


# ================= Akun Merchant =================

def _accounts_params(params):
    q = str(params.get("q", "") or "")
    pos = str(params.get("pos", "") or "")
    try:
        page = int(params.get("page", "1") or 1)
    except ValueError:
        page = 1
    return q, pos, page


@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request):
    q, pos, page = _accounts_params(request.query_params)
    return render(request, "accounts.html",
                  accounts=db.list_accounts_page(q=q, pos=pos, page=page),
                  active_page="accounts")


def _filter_schedules(rows, q: str):
    q = (q or "").strip().lower()
    if not q:
        return rows
    return [s for s in rows if q in s["label"].lower() or q in s["username"].lower()
            or q in s["pos_code"].lower()]


def _sched_ctx(schedules, open_pos: str = "", q: str = "") -> dict:
    return {
        "schedules": schedules, "open_pos": open_pos, "q": q,
        "max_parallel": get_max_parallel(),
        "max_parallel_limit": MAX_PARALLEL_LIMIT,
        "max_parallel_env": bool(ENV_PARALLEL),
    }


@app.get("/schedules", response_class=HTMLResponse)
def schedules_page(request: Request):
    q = request.query_params.get("q", "")
    return render(request, "schedules.html", active_page="schedules",
                  **_sched_ctx(_filter_schedules(db.list_schedules(), q), q=q))


@app.get("/partials/accounts", response_class=HTMLResponse)
def accounts_partial(request: Request):
    q, pos, page = _accounts_params(request.query_params)
    return render(request, "_accounts_table.html",
                  accounts=db.list_accounts_page(q=q, pos=pos, page=page))


@app.get("/partials/schedules", response_class=HTMLResponse)
def schedules_partial(request: Request):
    q = request.query_params.get("q", "")
    return render(request, "_schedules.html",
                  **_sched_ctx(_filter_schedules(db.list_schedules(), q), q=q))


@app.post("/schedules/parallel", response_class=HTMLResponse)
async def save_max_parallel(request: Request):
    form = await request.form()
    q = str(form.get("q", "") or "")
    headers = {}
    if ENV_PARALLEL:
        hx_trigger(headers, {"toast": {"msg": f"Dikunci env SLA_MAX_PARALLEL={get_max_parallel()}", "kind": "error"}})
        return render(request, "_schedules.html", headers=headers,
                      **_sched_ctx(_filter_schedules(db.list_schedules(), q), q=q))
    try:
        val = int(str(form.get("max_parallel", "")).strip())
    except ValueError:
        val = 0
    if not 1 <= val <= MAX_PARALLEL_LIMIT:
        hx_trigger(headers, {"toast": {"msg": f"Maks paralel harus 1–{MAX_PARALLEL_LIMIT}", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    db.set_setting("max_parallel", str(val))
    hx_trigger(headers, {"toast": {"msg": f"Maks scraping bersamaan diubah ke {val} browser (berlaku langsung)",
                                   "kind": "success"}})
    return render(request, "_schedules.html", headers=headers,
                  **_sched_ctx(_filter_schedules(db.list_schedules(), q), q=q))


@app.post("/schedules/bulk", response_class=HTMLResponse)
async def bulk_schedule(request: Request):
    form = await request.form()
    scope = str(form.get("scope", "all")).strip()
    q = str(form.get("q", "") or "")
    enabled_raw = form.get("enabled")
    enabled = None if enabled_raw is None or str(enabled_raw).strip() == "" else (str(enabled_raw) == "1")
    interval_raw = form.get("interval_minutes")
    interval = None
    headers = {}
    if interval_raw is not None and str(interval_raw).strip() != "":
        try:
            interval = int(str(interval_raw).strip())
        except ValueError:
            interval = 0
        if interval < MIN_INTERVAL:
            hx_trigger(headers, {"toast": {"msg": "Interval minimal 1 menit", "kind": "error"}})
            return PlainTextResponse("", status_code=422, headers=headers)
    if enabled is None and interval is None:
        hx_trigger(headers, {"toast": {"msg": "Tidak ada perubahan jadwal", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    pos_code = None if scope == "all" else scope
    if pos_code is not None and pos_code not in crawlers.BY_CODE:
        hx_trigger(headers, {"toast": {"msg": f"POS {scope} tidak dikenal", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    n = db.bulk_set_schedule(enabled=enabled, pos_code=pos_code, interval_minutes=interval)
    label = "semua merchant" if pos_code is None else crawlers.BY_CODE[pos_code].name
    if enabled is not None and interval is not None:
        msg = f"Jadwal {label} {'diaktifkan' if enabled else 'dinonaktifkan'} · tiap {interval} menit ({n} akun)"
    elif interval is not None:
        msg = f"Interval {label} diubah ke {interval} menit ({n} akun)"
    else:
        msg = f"Jadwal {label} {'diaktifkan' if enabled else 'dinonaktifkan'} ({n} akun)"
    hx_trigger(headers, {"toast": {"msg": msg, "kind": "success"}})
    return render(request, "_schedules.html", headers=headers,
                  **_sched_ctx(_filter_schedules(db.list_schedules(), q), open_pos=pos_code or "", q=q))


@app.post("/accounts/{account_id}/schedule", response_class=HTMLResponse)
async def save_schedule(request: Request, account_id: int):
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404)
    form = await request.form()
    q = str(form.get("q", "") or "")
    try:
        interval = int(str(form.get("interval_minutes", "")).strip())
    except ValueError:
        interval = 0
    enabled = form.get("enabled") == "1"
    open_pos = str(form.get("open_pos", "")).strip()
    headers = {}
    if interval < MIN_INTERVAL:
        hx_trigger(headers, {"toast": {"msg": "Interval minimal 1 menit", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    db.upsert_schedule(account_id, enabled, interval)
    hx_trigger(headers, {"toast": {"msg": f"Jadwal {'diaktifkan' if enabled else 'dinonaktifkan'} — tiap {interval} menit, per tanggal (kemarin & hari ini) + auto FTP",
                                   "kind": "success"}})
    return render(request, "_schedules.html", headers=headers,
                  **_sched_ctx(_filter_schedules(db.list_schedules(), q), open_pos=open_pos or account["pos_code"], q=q))


@app.get("/accounts/{account_id}/schedule-branches", response_class=HTMLResponse)
def schedule_branches_modal(request: Request, account_id: int):
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404)
    return render(request, "_schedule_branches_modal.html", account=account,
                  branches=db.list_account_branches(account_id))


@app.post("/accounts/{account_id}/schedule-branches")
async def save_schedule_branches(request: Request, account_id: int):
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404)
    form = await request.form()
    keys = [str(k).strip() for k in form.getlist("branches") if str(k).strip()]
    headers = {}
    if not keys:
        hx_trigger(headers, {"toast": {"msg": "Pilih minimal satu cabang untuk jadwal otomatis", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    n = db.set_selected_branches(account_id, keys)
    hx_trigger(headers, {"toast": {"msg": f"Cabang jadwal {account['label']} disimpan ({n} cabang)",
                                   "kind": "success"}, "closeModal": True, "refreshSchedules": True})
    return PlainTextResponse("", status_code=200, headers=headers)


@app.get("/accounts/modal", response_class=HTMLResponse)
def account_modal(request: Request, id: int = 0, pos: str = ""):
    account = db.get_account(id) if id else None
    if account is not None:
        pos_code = account["pos_code"]
    elif pos in crawlers.BY_CODE:
        pos_code = pos
    else:
        pos_code = crawlers.REGISTRY[0].code if crawlers.REGISTRY else ""
    return render(request, "_account_modal.html", account=account,
                  pos_code=pos_code, pos_list=crawlers.REGISTRY)


@app.post("/accounts")
async def save_account(request: Request):
    form = await request.form()
    aid = int(form.get("id") or 0)
    pos_code = str(form.get("pos_code", ""))
    label = str(form.get("label", "")).strip()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    headers = {}
    if pos_code not in crawlers.BY_CODE or not label or not username or (not aid and not password):
        hx_trigger(headers, {"toast": {"msg": "Lengkapi POS, label, username" +
                                       (" dan password" if not aid else ""), "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    if aid:
        acc = db.get_account(aid)
        if acc is None:
            raise HTTPException(404)
        if username != acc["username"]:
            if db.account_has_jobs(aid):
                hx_trigger(headers, {"toast": {"msg": "Username tidak bisa diubah selama akun punya job: "
                                               "sesi lama akan terpakai. Hapus job-nya dulu, atau buat akun baru.",
                                               "kind": "error"}, "closeModal": True})
                return PlainTextResponse("", status_code=409, headers=headers)
            shutil.rmtree(profile_dir(aid), ignore_errors=True)  # sesi profil milik username lama
        enc = crypto.encrypt(password) if password else None
        db.update_account(aid, label, username, enc)
        msg = "Akun diperbarui" + (" (password baru tersimpan terenkripsi)" if password else "")
    else:
        db.create_account(pos_code, label, username, crypto.encrypt(password))
        msg = "Akun tersimpan terenkripsi (AES-256-GCM)"
    hx_trigger(headers, {"toast": {"msg": msg, "kind": "success"},
                         "closeModal": True, "refreshAccounts": True, "refreshSchedules": True})
    return PlainTextResponse("", status_code=204, headers=headers)


@app.get("/accounts/{account_id}/delete-confirm", response_class=HTMLResponse)
def delete_account_confirm(request: Request, account_id: int):
    acc = db.get_account(account_id)
    if acc is None:
        raise HTTPException(404)
    return render(request, "_delete_account_modal.html", account=acc,
                  has_jobs=db.account_has_jobs(account_id))


@app.post("/accounts/{account_id}/delete")
def delete_account(request: Request, account_id: int):
    headers = {}
    if db.account_has_jobs(account_id):
        hx_trigger(headers, {"toast": {"msg": "Ditolak (E17): akun masih punya job. Hapus job-nya dulu.",
                                       "kind": "error"}, "closeModal": True})
        return PlainTextResponse("", status_code=409, headers=headers)
    db.delete_account(account_id)
    shutil.rmtree(profile_dir(account_id), ignore_errors=True)  # S6: profil browser ikut hilang
    hx_trigger(headers, {"toast": {"msg": "Akun + profil browser dihapus", "kind": "success"},
                         "closeModal": True, "refreshAccounts": True, "refreshSchedules": True})
    return PlainTextResponse("", status_code=204, headers=headers)


# ================= FTP (T26: kirim Excel otomatis) =================

FTP_DEFAULT_HOST = "149.129.237.207"
FTP_DEFAULT_PORT = 21
FTP_DEFAULT_USER = "local-scraping"
UPLOAD_LABEL = {"pending": "Antri", "uploading": "Mengirim", "done": "Terkirim", "failed": "Gagal"}
templates.env.globals["upload_label"] = UPLOAD_LABEL


def _ftp_ctx(q: str = "", page: int = 1, **kw):
    settings = db.get_ftp_settings()
    base = {"ftp_host": settings["host"] if settings else FTP_DEFAULT_HOST,
            "ftp_port": settings["port"] if settings else FTP_DEFAULT_PORT,
            "ftp_username": settings["username"] if settings else FTP_DEFAULT_USER,
            "ftp_has_password": bool(settings and settings["password_enc"]),
            "ftp_configured": db.ftp_configured(),
            "uploads": db.list_uploads(q=q, page=page),
            "active_page": "ftp"}
    base.update(kw)
    return base


@app.get("/ftp", response_class=HTMLResponse)
def ftp_page(request: Request):
    q = request.query_params.get("q", "")
    try:
        page = int(request.query_params.get("page", "1") or 1)
    except ValueError:
        page = 1
    return render(request, "ftp.html", **_ftp_ctx(q=q, page=page))


def _ftp_form_values(form):
    """Nilai form (host/port/username/password) dengan fallback settings tersimpan."""
    settings = db.get_ftp_settings()
    host = str(form.get("host") or "").strip() or (settings["host"] if settings else FTP_DEFAULT_HOST)
    username = str(form.get("username") or "").strip() or (settings["username"] if settings else FTP_DEFAULT_USER)
    port_raw = str(form.get("port") or "").strip()
    try:
        port = int(port_raw) if port_raw else (settings["port"] if settings else FTP_DEFAULT_PORT)
    except ValueError:
        port = 0
    password = str(form.get("password") or "")
    if not password and settings and settings["password_enc"]:
        password = crypto.decrypt(settings["password_enc"])
    return host, port, username, password


@app.post("/ftp", response_class=HTMLResponse)
async def save_ftp(request: Request):
    form = await request.form()
    host, port, username, password = _ftp_form_values(form)
    headers = {}
    if not host:
        hx_trigger(headers, {"toast": {"msg": "Host FTP wajib diisi", "kind": "error"}})
        return render(request, "_ftp_config.html", headers=headers, **_ftp_ctx())
    if not 1 <= port <= 65535:
        hx_trigger(headers, {"toast": {"msg": "Port FTP harus 1–65535", "kind": "error"}})
        return render(request, "_ftp_config.html", headers=headers, **_ftp_ctx())
    raw_pw = str(form.get("password") or "")
    enc = crypto.encrypt(password) if password else None  # kosong = pertahankan password lama
    db.set_ftp_settings(host, port, username, enc)
    if db.ftp_configured():
        hx_trigger(headers, {"toast": {"msg": "Koneksi FTP tersimpan" +
                                       (" (password baru terenkripsi)" if raw_pw else ""),
                                       "kind": "success"}, "refreshFtpHistory": True})
    else:
        hx_trigger(headers, {"toast": {"msg": "Host/port tersimpan, tetapi password FTP belum diisi — status masih Belum lengkap",
                                       "kind": "warning"}, "refreshFtpHistory": True})
    return render(request, "_ftp_config.html", headers=headers, **_ftp_ctx())


@app.post("/ftp/test", response_class=PlainTextResponse)
async def test_ftp(request: Request):
    form = await request.form()
    host, port, username, password = _ftp_form_values(form)
    raw_pw = str(form.get("password") or "")
    headers = {}
    if not host or not 1 <= port <= 65535:
        hx_trigger(headers, {"toast": {"msg": "Isi host dan port (1–65535) dulu", "kind": "error"}})
        return PlainTextResponse("", status_code=200, headers=headers)
    if not password:
        hx_trigger(headers, {"toast": {"msg": "Password FTP belum diisi — tes butuh kredensial lengkap",
                                       "kind": "error"}})
        return PlainTextResponse("", status_code=200, headers=headers)
    try:
        ftp.test_connection(host, port, username, password)  # tidak menyimpan apa pun
        hint = " Klik Simpan untuk menyimpan." if (raw_pw or not db.ftp_configured()) else ""
        hx_trigger(headers, {"toast": {"msg": f"Tes koneksi OK — {host}:{port} sebagai {username}.{hint}",
                                       "kind": "success"}})
    except ftp.FtpError as exc:
        hx_trigger(headers, {"toast": {"msg": crypto.redact(f"Tes koneksi gagal [{exc.code}] {exc.message}"),
                                       "kind": "error"}})
    except Exception as exc:
        hx_trigger(headers, {"toast": {"msg": crypto.redact_exc(exc), "kind": "error"}})
    return PlainTextResponse("", status_code=200, headers=headers)


@app.get("/partials/ftp-history", response_class=HTMLResponse)
def ftp_history_partial(request: Request):
    q = request.query_params.get("q", "")
    try:
        page = int(request.query_params.get("page", "1") or 1)
    except ValueError:
        page = 1
    return render(request, "_ftp_history.html", uploads=db.list_uploads(q=q, page=page))


@app.post("/accounts/{account_id}/ftp-auto", response_class=HTMLResponse)
async def toggle_account_ftp_auto(request: Request, account_id: int):
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404)
    form = await request.form()
    enabled = form.get("enabled") == "1"
    q, pos, page = _accounts_params(form)
    db.set_account_ftp_auto(account_id, enabled)
    headers = {}
    hx_trigger(headers, {"toast": {"msg": f"Kirim otomatis {'diaktifkan' if enabled else 'dinonaktifkan'} "
                                          f"untuk {account['label']}", "kind": "success"}})
    return render(request, "_accounts_table.html",
                  accounts=db.list_accounts_page(q=q, pos=pos, page=page), headers=headers)


@app.post("/jobs/{job_id}/upload", response_class=HTMLResponse)
def upload_job(request: Request, job_id: int):
    if db.get_job(job_id) is None:
        raise HTTPException(404)
    headers = {}
    if not any(b["status"] == "done" for b in db.get_branches(job_id)):
        hx_trigger(headers, {"toast": {"msg": "Kirim FTP aktif setelah minimal satu cabang selesai",
                                       "kind": "error"}})
        return render(request, "_job_live.html", status_code=409, headers=headers,
                      **_live_ctx(request, job_id))
    db.request_upload(job_id)
    hx_trigger(headers, {"toast": {"msg": "Upload dijadwalkan", "kind": "success"}})
    return render(request, "_job_live.html", headers=headers, **_live_ctx(request, job_id))


@app.post("/jobs/{job_id}/upload-cancel", response_class=HTMLResponse)
def cancel_job_upload(request: Request, job_id: int):
    if db.get_job(job_id) is None:
        raise HTTPException(404)
    db.set_job_auto_upload(job_id, False)
    db.cancel_upload(job_id)
    headers = {}
    hx_trigger(headers, {"toast": {"msg": "Kirim FTP dibatalkan untuk job ini", "kind": "success"}})
    return render(request, "_job_live.html", headers=headers, **_live_ctx(request, job_id))


# ================= Import POS (plugin manual) =================

def _plugins_ctx():
    return {"plugins": plugins.list_plugins()}


@app.get("/plugins", response_class=HTMLResponse)
def plugins_page(request: Request):
    return render(request, "plugins.html", active_page="plugins", **_plugins_ctx())


@app.post("/plugins/import", response_class=HTMLResponse)
async def import_plugin(request: Request):
    form = await request.form()
    upload = form.get("file")
    headers = {}
    data = await upload.read() if upload is not None and hasattr(upload, "read") else b""
    try:
        entry = plugins.import_bytes(data)
    except ValueError as exc:
        # 200 + toast error: htmx tidak swap non-2xx; pola penolakan rumah = save_schedule
        hx_trigger(headers, {"toast": {"msg": str(exc), "kind": "error"}, "refreshPlugins": True})
        return render(request, "_plugins_table.html", headers=headers, **_plugins_ctx())
    msg = (f"POS bawaan {entry['name']} ({entry['code']}) diperbarui (override) — akun & jadwal lama otomatis memakai script baru"
           if entry.get("override") else
           f"POS {entry['name']} ({entry['code']}) siap dipakai — buat akun merchant untuk POS ini")
    hx_trigger(headers, {"toast": {"msg": msg, "kind": "success"}, "refreshPlugins": True})
    return render(request, "_plugins_table.html", headers=headers, **_plugins_ctx())


@app.post("/plugins/{code}/delete", response_class=HTMLResponse)
def delete_plugin(request: Request, code: str):
    headers = {}
    was_override = code in plugins.BUILTIN
    if not plugins.delete(code):
        raise HTTPException(404)
    msg = (f"Override POS {code} dihapus — kembali memakai versi bawaan aplikasi"
           if was_override else
           f"POS {code} dihapus — akun terkait tidak bisa job baru sampai file diimport lagi")
    hx_trigger(headers, {"toast": {"msg": msg, "kind": "success"}, "refreshPlugins": True})
    return render(request, "_plugins_table.html", headers=headers, **_plugins_ctx())


# ================= Pengaturan aplikasi =================

def _settings_ctx() -> dict:
    return {
        "max_parallel": get_max_parallel(),
        "max_parallel_limit": MAX_PARALLEL_LIMIT,
        "max_parallel_env": bool(ENV_PARALLEL),
    }


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render(request, "settings.html", active_page="settings", **_settings_ctx())


@app.post("/settings/parallel", response_class=HTMLResponse)
async def save_settings_parallel(request: Request):
    form = await request.form()
    headers = {}
    if ENV_PARALLEL:
        hx_trigger(headers, {"toast": {"msg": f"Dikunci env SLA_MAX_PARALLEL={get_max_parallel()}", "kind": "error"}})
        return render(request, "_settings_parallel.html", headers=headers, **_settings_ctx())
    try:
        val = int(str(form.get("max_parallel", "")).strip())
    except ValueError:
        val = 0
    if not 1 <= val <= MAX_PARALLEL_LIMIT:
        hx_trigger(headers, {"toast": {"msg": f"Maks paralel harus 1–{MAX_PARALLEL_LIMIT}", "kind": "error"}})
        return PlainTextResponse("", status_code=422, headers=headers)
    db.set_setting("max_parallel", str(val))
    hx_trigger(headers, {"toast": {"msg": f"Maks scraping bersamaan diubah ke {val} browser (berlaku langsung)",
                                   "kind": "success"}})
    return render(request, "_settings_parallel.html", headers=headers, **_settings_ctx())


@app.get("/settings/app-log", response_class=PlainTextResponse)
def settings_app_log():
    """100 baris terakhir data/app.log (redacted) + info lingkungan utk debugging developer."""
    ver = templates.env.globals.get("app_version", "")
    mode = "headless" if browser.HEADLESS else "headed"
    plug_list = ", ".join(
        f"{p['code']}@v{p.get('version') or '?'}" + ("*" if p.get("override") else "")
        for p in plugins.list_plugins() if not p.get("error")
    ) or "(tidak ada)"
    header = [
        "=== Log Aplikasi · Scraping Lokal Otomatis ===",
        f"Versi App : {ver} ({platform.system()} {platform.release()} · Python {platform.python_version()} · {mode})",
        f"Plugin    : {plug_list}",
        "",
    ]
    lp = log_path()
    tail = []
    if lp.exists():
        try:
            with open(lp, encoding="utf-8", errors="replace") as f:
                tail = [line.rstrip("\r\n") for line in deque(f, maxlen=100)]
        except OSError as exc:
            tail = [f"(gagal membaca {lp.name}: {exc})"]
    if not tail:
        tail = ["(belum ada catatan di app.log)"]
    return PlainTextResponse(crypto.redact("\n".join(header + tail)))


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True})


@app.exception_handler(404)
async def not_found(request: Request, exc):
    if request.headers.get("hx-request"):
        return PlainTextResponse("Tidak ditemukan", status_code=404)
    return render(request, "error.html", status_code=404,
                  message="Halaman atau data tidak ditemukan.", active_page="")