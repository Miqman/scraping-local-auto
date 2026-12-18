"""SQLite WAL — sumber kebenaran status (PRD §9). Koneksi per operasi."""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from .paths import db_path

_local = threading.local()
_write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pos_code TEXT NOT NULL,
    label TEXT NOT NULL,
    username TEXT NOT NULL,
    password_enc BLOB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    pos_code TEXT NOT NULL,
    date_from TEXT NOT NULL,
    date_to TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS job_branches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    branch_key TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    trx_count INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    job_branch_id INTEGER NOT NULL REFERENCES job_branches(id) ON DELETE CASCADE,
    trx_id TEXT NOT NULL,
    trx_date TEXT NOT NULL,
    grand_total REAL,
    total_price REAL,
    total_tax REAL,
    raw_json TEXT NOT NULL,
    UNIQUE(account_id, trx_id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_branches_job ON job_branches(job_id);
CREATE INDEX IF NOT EXISTS idx_trx_branch ON transactions(job_branch_id);
"""

JOB_ACTIVE = ("queued", "running", "waiting_user")
BRANCH_ACTIVE = ("pending", "running", "waiting_user")
RETENTION_DAYS = 7


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def conn():
    """Koneksi per operasi; WAL mengizinkan baca saat tulis."""
    c = sqlite3.connect(db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def init() -> None:
    with conn() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        # Token sesi per akun (padanan langkah wajib "token ke DB cartenz" di referensi Java Majoo)
        c.execute("CREATE TABLE IF NOT EXISTS sessions ("
                  "account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,"
                  "token_enc BLOB NOT NULL, updated_at TEXT NOT NULL)")
        # Jadwal interval menit per akun (hanya berjalan saat aplikasi terbuka)
        c.execute("CREATE TABLE IF NOT EXISTS schedules ("
                  "account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,"
                  "enabled INTEGER NOT NULL DEFAULT 0,"
                  "interval_minutes INTEGER NOT NULL DEFAULT 60,"
                  "last_run_at TEXT,"
                  "updated_at TEXT NOT NULL)")
        # Migrasi idempoten: jadwal harian lama (run_at) -> interval 1440 menit
        cols = [r["name"] for r in c.execute("PRAGMA table_info(schedules)")]
        if "run_at" in cols:
            c.execute("CREATE TABLE schedules_new ("
                      "account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,"
                      "enabled INTEGER NOT NULL DEFAULT 0,"
                      "interval_minutes INTEGER NOT NULL DEFAULT 60,"
                      "last_run_at TEXT,"
                      "updated_at TEXT NOT NULL)")
            c.execute("INSERT INTO schedules_new(account_id,enabled,interval_minutes,last_run_at,updated_at) "
                      "SELECT account_id, enabled, 1440,"
                      " CASE WHEN last_run_date IS NOT NULL THEN last_run_date || 'T' || run_at || ':00' END,"
                      " updated_at FROM schedules")
            c.execute("DROP TABLE schedules")
            c.execute("ALTER TABLE schedules_new RENAME TO schedules")
        # Migrasi idempoten: dedup transaksi per akun (lintas job), bukan per cabang.
        # Baris lama tanpa account_id -> backfill dari job; duplikat (account,trx_id)
        # dibuang mempertahankan versi terbaru (job_branch_id terbesar = run terakhir).
        tcols = [r["name"] for r in c.execute("PRAGMA table_info(transactions)")]
        if "account_id" not in tcols:
            c.execute("CREATE TABLE transactions_new ("
                      "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                      "account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,"
                      "job_branch_id INTEGER NOT NULL REFERENCES job_branches(id) ON DELETE CASCADE,"
                      "trx_id TEXT NOT NULL, trx_date TEXT NOT NULL,"
                      "grand_total REAL, total_price REAL, total_tax REAL,"
                      "raw_json TEXT NOT NULL, UNIQUE(account_id, trx_id))")
            c.execute("INSERT INTO transactions_new(account_id,job_branch_id,trx_id,trx_date,"
                      "grand_total,total_price,total_tax,raw_json) "
                      "SELECT j.account_id, t.job_branch_id, t.trx_id, t.trx_date,"
                      " t.grand_total, t.total_price, t.total_tax, t.raw_json "
                      "FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id "
                      "JOIN jobs j ON j.id=b.job_id "
                      "WHERE t.id IN (SELECT MAX(t2.id) FROM transactions t2 "
                      " JOIN job_branches b2 ON b2.id=t2.job_branch_id "
                      " JOIN jobs j2 ON j2.id=b2.job_id "
                      " GROUP BY j2.account_id, t2.trx_id)")
            c.execute("DROP TABLE transactions")
            c.execute("ALTER TABLE transactions_new RENAME TO transactions")
            c.execute("CREATE INDEX IF NOT EXISTS idx_trx_branch ON transactions(job_branch_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_trx_account ON transactions(account_id)")
            c.execute("UPDATE job_branches SET trx_count=(SELECT COUNT(*) FROM transactions "
                      "WHERE job_branch_id=job_branches.id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_trx_account ON transactions(account_id)")
        # T26: konfigurasi FTP (satu baris) + status upload per job (DB = sumber kebenaran)
        c.execute("CREATE TABLE IF NOT EXISTS ftp_settings ("
                  "id INTEGER PRIMARY KEY CHECK (id = 1),"
                  "host TEXT NOT NULL DEFAULT '', port INTEGER NOT NULL DEFAULT 21,"
                  "username TEXT NOT NULL DEFAULT '', password_enc BLOB,"
                  "updated_at TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS job_uploads ("
                  "job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,"
                  "status TEXT NOT NULL DEFAULT 'pending',"
                  "remote_path TEXT, size_bytes INTEGER,"
                  "attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT,"
                  "error TEXT, uploaded_at TEXT, updated_at TEXT NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_uploads_updated ON job_uploads(updated_at DESC)")
        # Migrasi idempoten: flag kirim otomatis per akun + override per job (opt-in)
        acols = [r["name"] for r in c.execute("PRAGMA table_info(accounts)")]
        if "ftp_auto" not in acols:
            c.execute("ALTER TABLE accounts ADD COLUMN ftp_auto INTEGER NOT NULL DEFAULT 0")
        jcols = [r["name"] for r in c.execute("PRAGMA table_info(jobs)")]
        if "auto_upload" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN auto_upload INTEGER NOT NULL DEFAULT 0")
        if "split_daily" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN split_daily INTEGER NOT NULL DEFAULT 0")
        if "error" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN error TEXT")
        if "trace" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN trace TEXT")
        bcols = [r["name"] for r in c.execute("PRAGMA table_info(job_branches)")]
        if "trace" not in bcols:
            c.execute("ALTER TABLE job_branches ADD COLUMN trace TEXT")
        # Katalog cabang per akun + pilihan cabang default untuk jadwal otomatis & Job Baru
        c.execute("CREATE TABLE IF NOT EXISTS account_branches ("
                  "account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,"
                  "branch_key TEXT NOT NULL, branch_name TEXT NOT NULL,"
                  "selected INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,"
                  "PRIMARY KEY (account_id, branch_key))")
        c.execute("CREATE TABLE IF NOT EXISTS app_settings ("
                  "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
        # Antrean event error terbaru untuk popup notifikasi pojok kanan bawah
        c.execute("CREATE TABLE IF NOT EXISTS error_events ("
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  "kind TEXT NOT NULL,"
                  "job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE,"
                  "pos_code TEXT NOT NULL DEFAULT '',"
                  "account_label TEXT NOT NULL DEFAULT '',"
                  "stage TEXT NOT NULL DEFAULT '',"
                  "code TEXT NOT NULL DEFAULT 'unknown',"
                  "summary TEXT NOT NULL,"
                  "created_at TEXT NOT NULL)")
        av = c.execute("PRAGMA auto_vacuum").fetchone()[0]
    if av != 2:  # 2 = INCREMENTAL; konversi satu kali agar DELETE bisa menyusutkan file DB
        _vacuum_step(full=True)


def _vacuum_step(full: bool = False) -> None:
    """Klaim ulang halaman kosong SQLite di disk (dijalankan di luar transaksi)."""
    with _write_lock:
        c = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
        try:
            if full:
                c.execute("PRAGMA auto_vacuum = INCREMENTAL")
                c.execute("VACUUM")
            else:
                c.execute("PRAGMA incremental_vacuum(200)")
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            c.close()


def recover_interrupted() -> int:
    """E5: job/cabang aktif saat proses mati -> failed [interrupted]. Data committed tetap utuh."""
    ts = now()
    with conn() as c:
        jobs = c.execute(
            "SELECT id FROM jobs WHERE status IN ('queued','running','waiting_user')"
        ).fetchall()
        for j in jobs:
            c.execute(
                "UPDATE job_branches SET status='failed', error='[interrupted] Aplikasi tertutup saat job berjalan; data cabang selesai tetap tersimpan. Retry untuk melanjutkan.', updated_at=? "
                "WHERE job_id=? AND status IN ('pending','running','waiting_user')",
                (ts, j["id"]),
            )
            c.execute(
                "UPDATE jobs SET status='failed', finished_at=?, "
                "error=COALESCE(NULLIF(error, ''), '[interrupted] Aplikasi tertutup saat job berjalan; retry untuk melanjutkan.') "
                "WHERE id=?", (ts, j["id"])
            )
        return len(jobs)


def purge_old_jobs(days: int = RETENTION_DAYS) -> int:
    """E18: retensi 7 hari, cascade ke cabang/transaksi/upload. Akun tidak pernah dihapus otomatis."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    with conn() as c:
        cur = c.execute(
            "DELETE FROM jobs WHERE created_at < ? "
            "AND status NOT IN ('queued','running','waiting_user','awaiting_branches')",
            (cutoff,),
        )
        deleted = cur.rowcount
        c.execute("DELETE FROM error_events WHERE created_at < ?", (cutoff,))
    if deleted:
        _vacuum_step(full=False)
    return deleted


def prune_superseded_jobs(job_id: int) -> int:
    """Hapus job lama (done/partial/failed) pada (akun, date_from, date_to) yang sama bila seluruh
    cabangnya tercakup oleh job_id yang baru selesai done (hindari duplikasi riwayat & bengkak DB)."""
    with _write_lock, conn() as c:
        j = c.execute(
            "SELECT account_id, date_from, date_to, status FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if j is None or j["status"] != "done":
            return 0
        new_keys = {r["branch_key"] for r in c.execute(
            "SELECT branch_key FROM job_branches WHERE job_id=? AND status='done'", (job_id,)
        ).fetchall()}
        if not new_keys:
            return 0
        older = c.execute(
            "SELECT id FROM jobs WHERE account_id=? AND date_from=? AND date_to=? AND id<? "
            "AND status IN ('done','partial','failed') "
            "AND NOT EXISTS (SELECT 1 FROM job_uploads u WHERE u.job_id=jobs.id AND u.status='uploading')",
            (j["account_id"], j["date_from"], j["date_to"], job_id),
        ).fetchall()
        removed = 0
        for o in older:
            old_keys = {r["branch_key"] for r in c.execute(
                "SELECT branch_key FROM job_branches WHERE job_id=?", (o["id"],)
            ).fetchall()}
            if old_keys <= new_keys:
                c.execute("DELETE FROM jobs WHERE id=?", (o["id"],))
                removed += 1
    if removed:
        _vacuum_step(full=False)
    return removed


# ---------- accounts ----------

def create_account(pos_code: str, label: str, username: str, password_enc: bytes) -> int:
    ts = now()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO accounts(pos_code,label,username,password_enc,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (pos_code, label, username, password_enc, ts, ts),
        )
        return cur.lastrowid


def update_account(account_id: int, label: str, username: str,
                   password_enc: Optional[bytes] = None) -> None:
    ts = now()
    with conn() as c:
        if password_enc is not None:
            c.execute(
                "UPDATE accounts SET label=?, username=?, password_enc=?, updated_at=? WHERE id=?",
                (label, username, password_enc, ts, account_id),
            )
        else:
            c.execute(
                "UPDATE accounts SET label=?, username=?, updated_at=? WHERE id=?",
                (label, username, ts, account_id),
            )


def get_account(account_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()


def list_accounts() -> list:
    with conn() as c:
        return c.execute("SELECT * FROM accounts ORDER BY pos_code, label").fetchall()


def list_accounts_page(q: str = "", pos: str = "", page: int = 1, page_size: int = 15) -> dict:
    """Daftar akun merchant dengan filter POS, pencarian, status jadwal, dan paginasi."""
    q = (q or "").strip()
    pos = (pos or "").strip()
    where, vals = [], []
    if pos:
        where.append("a.pos_code = ?")
        vals.append(pos)
    if q:
        where.append("(a.label LIKE ? OR a.username LIKE ? OR a.pos_code LIKE ?)")
        vals += [f"%{q}%"] * 3
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with conn() as c:
        pos_counts = {
            r["pos_code"]: r["n"]
            for r in c.execute("SELECT pos_code, COUNT(*) n FROM accounts GROUP BY pos_code ORDER BY pos_code").fetchall()
        }
        all_total = sum(pos_counts.values())
        total = c.execute(f"SELECT COUNT(*) n FROM accounts a {w}", vals).fetchone()["n"]
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, pages))
        rows = c.execute(
            f"SELECT a.*, COALESCE(s.enabled, 0) AS schedule_enabled,"
            f" COALESCE(s.interval_minutes, 60) AS interval_minutes "
            f"FROM accounts a LEFT JOIN schedules s ON s.account_id = a.id {w} "
            f"ORDER BY a.pos_code, a.label LIMIT ? OFFSET ?",
            vals + [page_size, (page - 1) * page_size],
        ).fetchall()
    return {"rows": rows, "total": total, "all_total": all_total, "pos_counts": pos_counts,
            "page": page, "pages": pages, "page_size": page_size, "q": q, "pos": pos}


def account_has_jobs(account_id: int) -> bool:
    with conn() as c:
        r = c.execute("SELECT 1 FROM jobs WHERE account_id=? LIMIT 1", (account_id,)).fetchone()
        return r is not None


def delete_account(account_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM accounts WHERE id=?", (account_id,))


# ---------- jobs ----------

def create_job(account_id: int, pos_code: str, date_from: str, date_to: str,
               branches: list, auto_upload: bool = False, split_daily: bool = False) -> int:
    """branches: list (key, name); kosong = auto-fetch setelah login (PRD §6, E14).
    auto_upload: kirim Excel ke FTP otomatis setelah job selesai (T26).
    split_daily: pecah export (ZIP) & upload FTP per tanggal dalam rentang."""
    ts = now()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO jobs(account_id,pos_code,date_from,date_to,status,auto_upload,split_daily,created_at) "
            "VALUES(?,?,?,?, 'queued', ?, ?, ?)",
            (account_id, pos_code, date_from, date_to, int(auto_upload), int(split_daily), ts),
        )
        job_id = cur.lastrowid
        for key, name in branches:
            c.execute(
                "INSERT INTO job_branches(job_id,branch_key,branch_name,status,updated_at) VALUES(?,?,?,'pending',?)",
                (job_id, key, name, ts),
            )
        return job_id


def get_job(job_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT j.*, a.label AS account_label, a.username AS account_username "
            "FROM jobs j JOIN accounts a ON a.id=j.account_id WHERE j.id=?",
            (job_id,),
        ).fetchone()


def get_branches(job_id: int) -> list:
    with conn() as c:
        return c.execute(
            "SELECT * FROM job_branches WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()


def get_branch(branch_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM job_branches WHERE id=?", (branch_id,)).fetchone()


def set_job_status(job_id: int, status: str) -> None:
    ts = now()
    finished = ts if status in ("done", "partial", "failed") else None
    with conn() as c:
        c.execute(
            "UPDATE jobs SET status=?, finished_at=? WHERE id=?",
            (status, finished, job_id),
        )


def refresh_job_status(job_id: int, executing: bool = False) -> str:
    """Status job diturunkan dari cabang; DB = sumber kebenaran.
    executing=True: eksekusi masih hidup (teardown) -> status terminal ditahan
    agar retry tidak balapan dengan finally run_job."""
    with conn() as c:
        rows = c.execute(
            "SELECT status FROM job_branches WHERE job_id=?", (job_id,)
        ).fetchall()
        statuses = [r["status"] for r in rows]
        if not statuses:
            return "queued"  # menunggu auto-fetch cabang
        if "running" in statuses or "pending" in statuses:
            status = "running"
        elif "waiting_user" in statuses:
            status = "waiting_user"
        elif all(s == "done" for s in statuses):
            status = "done"
        elif all(s == "failed" for s in statuses):
            status = "failed"
        else:
            status = "partial"
        if executing and status in ("done", "partial", "failed"):
            status = "running"
        ts = now()
        finished = ts if status in ("done", "partial", "failed") else None
        c.execute(
            "UPDATE jobs SET status=?, finished_at=? WHERE id=?",
            (status, finished, job_id),
        )
        return status


def set_job_error(job_id: int, error: str, trace: Optional[str] = None) -> None:
    """Simpan error & konteks diagnostik level-job (penting saat job gagal sebelum cabang ada)."""
    with _write_lock, conn() as c:
        if trace is not None:
            c.execute("UPDATE jobs SET error=?, trace=? WHERE id=?", (error, trace, job_id))
        else:
            c.execute("UPDATE jobs SET error=? WHERE id=?", (error, job_id))


def clear_job_error(job_id: int) -> None:
    with _write_lock, conn() as c:
        c.execute("UPDATE jobs SET error='', trace='' WHERE id=?", (job_id,))


def set_branch_status(branch_id: int, status: str, error: Optional[str] = None,
                      attempts: Optional[int] = None, trx_count: Optional[int] = None,
                      executing: bool = False, trace: Optional[str] = None) -> None:
    ts = now()
    with conn() as c:
        sets = ["status=?", "updated_at=?"]
        vals = [status, ts]
        if error is not None:
            sets.append("error=?")
            vals.append(error)
        if trace is not None:
            sets.append("trace=?")
            vals.append(trace)
        if attempts is not None:
            sets.append("attempts=?")
            vals.append(attempts)
        if trx_count is not None:
            sets.append("trx_count=?")
            vals.append(trx_count)
        vals.append(branch_id)
        c.execute(f"UPDATE job_branches SET {', '.join(sets)} WHERE id=?", vals)
        job_id = c.execute("SELECT job_id FROM job_branches WHERE id=?", (branch_id,)).fetchone()["job_id"]
    refresh_job_status(job_id, executing=executing)


def insert_branches(job_id: int, branches: list) -> None:
    ts = now()
    with conn() as c:
        for key, name in branches:
            c.execute(
                "INSERT INTO job_branches(job_id,branch_key,branch_name,status,updated_at) VALUES(?,?,?,'pending',?)",
                (job_id, key, name, ts),
            )


def queued_jobs(exclude_account_ids: set, limit: int) -> list:
    if limit <= 0:
        return []
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY id"
        ).fetchall()
    out = []
    for r in rows:
        if r["account_id"] in exclude_account_ids:
            continue
        out.append(r)
        exclude_account_ids.add(r["account_id"])
        if len(out) >= limit:
            break
    return out


def claim_next_queued(account_id: int, pos_code: str) -> Optional[int]:
    """Klaim job queued tertua akun ini -> 'running' untuk dijalankan di sesi browser yang
    masih terbuka (runner). None bila tidak ada / sudah diambil pihak lain."""
    with _write_lock, conn() as c:
        r = c.execute("SELECT id FROM jobs WHERE account_id=? AND pos_code=? AND status='queued' "
                      "ORDER BY id LIMIT 1", (account_id, pos_code)).fetchone()
        if r is None:
            return None
        cur = c.execute("UPDATE jobs SET status='running', finished_at=NULL WHERE id=? AND status='queued'",
                        (r["id"],))
        return r["id"] if cur.rowcount == 1 else None


def active_jobs() -> list:
    with conn() as c:
        return c.execute(
            "SELECT * FROM jobs WHERE status IN ('running','waiting_user') ORDER BY id"
        ).fetchall()


def job_stats(latest: bool = True) -> dict:
    """Hitung job per status. latest=True: hanya job terbaru per akun (konsisten dgn tabel)."""
    scope = ("WHERE id IN (SELECT MAX(j2.id) FROM jobs j2 GROUP BY j2.account_id)"
             if latest else "")
    with conn() as c:
        rows = c.execute(f"SELECT status, COUNT(*) n FROM jobs {scope} GROUP BY status").fetchall()
    stats = {s: 0 for s in ("queued", "running", "waiting_user", "awaiting_branches", "done", "partial", "failed")}
    for r in rows:
        stats[r["status"]] = r["n"]
    return stats


def list_jobs(q: str = "", status: str = "", pos: str = "", date_from: str = "",
              date_to: str = "", sort: str = "id", direction: str = "desc",
              page: int = 1, page_size: int = 10, latest: bool = True) -> dict:
    sort_col = {"id": "j.id", "created_at": "j.created_at", "status": "j.status",
                "branches": "done_count"}.get(sort, "j.id")
    direction = "ASC" if direction == "asc" else "DESC"
    where, vals = [], []
    if q:
        where.append("(a.label LIKE ? OR j.pos_code LIKE ? OR CAST(j.id AS TEXT) LIKE ?)")
        vals += [f"%{q}%"] * 3
    if status:
        where.append("j.status = ?")
        vals.append(status)
    if pos:
        where.append("j.pos_code = ?")
        vals.append(pos)
    if date_from:
        where.append("j.date_to >= ?")
        vals.append(date_from)
    if date_to:
        where.append("j.date_from <= ?")
        vals.append(date_to)
    if latest:
        # job terbaru per akun saja (scheduler interval -> banyak run berulang)
        where.append("j.id IN (SELECT MAX(j2.id) FROM jobs j2 GROUP BY j2.account_id)")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with conn() as c:
        total = c.execute(
            f"SELECT COUNT(*) n FROM jobs j JOIN accounts a ON a.id=j.account_id {w}", vals
        ).fetchone()["n"]
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, pages))
        rows = c.execute(
            f"SELECT j.*, a.label AS account_label, "
            f"(SELECT COUNT(*) FROM job_branches b WHERE b.job_id=j.id) AS branch_total, "
            f"(SELECT COUNT(*) FROM job_branches b WHERE b.job_id=j.id AND b.status='done') AS done_count, "
            f"(SELECT COUNT(*) FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id WHERE b.job_id=j.id) AS trx_count, "
            f"(SELECT COALESCE(s.enabled,0) FROM schedules s WHERE s.account_id=j.account_id) AS is_scheduled "
            f"FROM jobs j JOIN accounts a ON a.id=j.account_id {w} "
            f"ORDER BY {sort_col} {direction}, j.id DESC LIMIT ? OFFSET ?",
            vals + [page_size, (page - 1) * page_size],
        ).fetchall()
    return {"rows": rows, "total": total, "page": page, "pages": pages,
            "page_size": page_size, "latest": latest}


def delete_job(job_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM jobs WHERE id=?", (job_id,))


# ---------- transactions ----------

def upsert_transactions(branch_id: int, rows: list) -> int:
    """Dedup per akun (account_id,trx_id) lintas job: trx sudah ada & identik -> skip;
    isi berubah -> update di tempat + pindah ke cabang run ini (versi terbaru menang).
    Retry dalam cabang tetap tidak mendobel (E10, W3). Return jumlah baris baru."""
    import json
    inserted = 0
    with _write_lock, conn() as c:
        acct = c.execute("SELECT j.account_id FROM job_branches b JOIN jobs j ON j.id=b.job_id "
                         "WHERE b.id=?", (branch_id,)).fetchone()
        if acct is None:
            return 0
        account_id = acct["account_id"]
        touched = set()
        for r in rows:
            raw = json.dumps(r, ensure_ascii=False, sort_keys=True)
            trx_id = str(r.get("trx_id"))
            old = c.execute("SELECT id, job_branch_id, raw_json FROM transactions "
                            "WHERE account_id=? AND trx_id=?", (account_id, trx_id)).fetchone()
            if old is None:
                c.execute(
                    "INSERT INTO transactions(account_id,job_branch_id,trx_id,trx_date,"
                    "grand_total,total_price,total_tax,raw_json) VALUES(?,?,?,?,?,?,?,?)",
                    (account_id, branch_id, trx_id, str(r.get("trx_date", "")),
                     _f(r.get("grand_total")), _f(r.get("total_price")), _f(r.get("total_tax")), raw),
                )
                inserted += 1
                touched.add(branch_id)
            elif old["raw_json"] != raw or old["job_branch_id"] != branch_id:
                # isi berubah ATAU milik run lain -> versi terbaru pindah ke cabang ini
                touched.add(old["job_branch_id"])
                c.execute(
                    "UPDATE transactions SET job_branch_id=?, trx_date=?, grand_total=?, "
                    "total_price=?, total_tax=?, raw_json=? WHERE id=?",
                    (branch_id, str(r.get("trx_date", "")), _f(r.get("grand_total")),
                     _f(r.get("total_price")), _f(r.get("total_tax")), raw, old["id"]),
                )
                touched.add(branch_id)
            # else: identik & sudah di cabang ini -> skip (tidak mendobel)
        for bid in touched:
            c.execute("UPDATE job_branches SET trx_count=(SELECT COUNT(*) FROM transactions "
                      "WHERE job_branch_id=?) WHERE id=?", (bid, bid))
    return inserted


def _f(v):
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def count_transactions(job_id: int) -> int:
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) n FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id WHERE b.job_id=?",
            (job_id,),
        ).fetchone()["n"]


def preview_transactions(job_id: int, page: int = 1, page_size: int = 25) -> dict:
    with conn() as c:
        total = c.execute(
            "SELECT COUNT(*) n FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id WHERE b.job_id=?",
            (job_id,),
        ).fetchone()["n"]
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, pages))
        rows = c.execute(
            "SELECT t.trx_id, t.trx_date, t.grand_total, t.total_tax, b.branch_name "
            "FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id "
            "WHERE b.job_id=? ORDER BY t.trx_date, t.id LIMIT ? OFFSET ?",
            (job_id, page_size, (page - 1) * page_size),
        ).fetchall()
    return {"rows": rows, "total": total, "page": page, "pages": pages}


def iter_transaction_batches(job_id: int, batch_size: int = 500):
    """E13: baca DB per batch (keyset), tidak memuat semua ke RAM."""
    last = 0
    while True:
        with conn() as c:
            rows = c.execute(
                "SELECT t.id, t.trx_id, t.trx_date, t.raw_json, b.branch_name "
                "FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id "
                "WHERE b.job_id=? AND t.id>? ORDER BY t.id LIMIT ?",
                (job_id, last, batch_size),
            ).fetchall()
        if not rows:
            return
        for r in rows:
            yield r
        last = rows[-1]["id"]
        if len(rows) < batch_size:
            return


def iter_transaction_batches_by_date(job_id: int, date_from: str, date_to: str,
                                     batch_size: int = 500):
    """E13: baca transaksi job per batch terurut per bucket tanggal (YYYY-MM-DD / 'other')
    agar export harian hanya membuka 1 workbook pada satu waktu (aman batas FD Windows)."""
    norm = (
        "CASE"
        " WHEN trim(t.trx_date) GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"
        "  THEN substr(trim(t.trx_date), 1, 10)"
        " WHEN trim(t.trx_date) GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]*'"
        "  THEN substr(trim(t.trx_date), 7, 4) || '-' || substr(trim(t.trx_date), 4, 2)"
        "       || '-' || substr(trim(t.trx_date), 1, 2)"
        " ELSE ''"
        " END"
    )
    base_sql = (
        f"WITH src AS ("
        f" SELECT t.id, t.trx_id, t.trx_date, t.raw_json, b.branch_name, ({norm}) AS nd"
        f" FROM transactions t JOIN job_branches b ON b.id=t.job_branch_id"
        f" WHERE b.job_id=?"
        f"), buck AS ("
        f" SELECT id, trx_id, trx_date, raw_json, branch_name,"
        f"  CASE WHEN nd BETWEEN ? AND ? THEN nd ELSE 'other' END AS day_bucket"
        f" FROM src"
        f")"
    )
    last_bucket, last_id = None, 0
    while True:
        with conn() as c:
            if last_bucket is None:
                rows = c.execute(
                    f"{base_sql} SELECT * FROM buck ORDER BY day_bucket, id LIMIT ?",
                    (job_id, date_from, date_to, batch_size),
                ).fetchall()
            else:
                rows = c.execute(
                    f"{base_sql} SELECT * FROM buck"
                    f" WHERE day_bucket > ? OR (day_bucket = ? AND id > ?)"
                    f" ORDER BY day_bucket, id LIMIT ?",
                    (job_id, date_from, date_to, last_bucket, last_bucket, last_id, batch_size),
                ).fetchall()
        if not rows:
            return
        for r in rows:
            yield r
        last_bucket = rows[-1]["day_bucket"]
        last_id = rows[-1]["id"]
        if len(rows) < batch_size:
            return


def save_account_branches(account_id: int, branches: list, default_selected: bool = False) -> None:
    """Simpan/perbarui katalog cabang akun; pertahankan pilihan selected yang sudah ada."""
    ts = now()
    sel = int(default_selected)
    with conn() as c:
        for key, name in branches:
            c.execute(
                "INSERT INTO account_branches(account_id,branch_key,branch_name,selected,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(account_id,branch_key) DO UPDATE SET "
                "branch_name=excluded.branch_name, "
                "selected=CASE WHEN ? THEN 1 ELSE account_branches.selected END, "
                "updated_at=excluded.updated_at",
                (account_id, key, name, sel, ts, sel),
            )


def set_selected_branches(account_id: int, keys: list) -> int:
    """Kunci pilihan cabang default jadwal untuk akun ini."""
    ts = now()
    uniq = [k for k in dict.fromkeys(keys) if k]
    with conn() as c:
        c.execute("UPDATE account_branches SET selected=0, updated_at=? WHERE account_id=?", (ts, account_id))
        if uniq:
            ph = ",".join("?" for _ in uniq)
            c.execute(
                f"UPDATE account_branches SET selected=1, updated_at=? "
                f"WHERE account_id=? AND branch_key IN ({ph})",
                [ts, account_id] + uniq,
            )
        return c.execute(
            "SELECT COUNT(*) n FROM account_branches WHERE account_id=? AND selected=1", (account_id,)
        ).fetchone()["n"]


def list_account_branches(account_id: int) -> list:
    with conn() as c:
        return c.execute(
            "SELECT branch_key, branch_name, selected FROM account_branches "
            "WHERE account_id=? ORDER BY branch_name, branch_key",
            (account_id,),
        ).fetchall()


def selected_branches(account_id: int) -> list:
    with conn() as c:
        return [(r["branch_key"], r["branch_name"]) for r in c.execute(
            "SELECT branch_key, branch_name FROM account_branches "
            "WHERE account_id=? AND selected=1 ORDER BY branch_name, branch_key",
            (account_id,),
        ).fetchall()]


def awaiting_branches_job_id(account_id: int) -> Optional[int]:
    with conn() as c:
        r = c.execute(
            "SELECT id FROM jobs WHERE account_id=? AND status='awaiting_branches' "
            "ORDER BY id DESC LIMIT 1",
            (account_id,),
        ).fetchone()
    return r["id"] if r else None


def confirm_job_branches(job_id: int, branches: list, save_default: bool = True) -> bool:
    """Konfirmasi cabang pada job awaiting_branches -> masukkan ke job_branches & antrikan."""
    if not branches:
        return False
    ts = now()
    with conn() as c:
        j = c.execute("SELECT account_id, status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if j is None or j["status"] != "awaiting_branches":
            return False
        for key, name in branches:
            c.execute(
                "INSERT INTO job_branches(job_id,branch_key,branch_name,status,updated_at) "
                "VALUES(?,?,?,'pending',?)",
                (job_id, key, name, ts),
            )
        if save_default:
            aid = j["account_id"]
            c.execute("UPDATE account_branches SET selected=0, updated_at=? WHERE account_id=?", (ts, aid))
            for key, name in branches:
                c.execute(
                    "INSERT INTO account_branches(account_id,branch_key,branch_name,selected,updated_at) "
                    "VALUES(?,?,?,1,?) ON CONFLICT(account_id,branch_key) DO UPDATE SET "
                    "branch_name=excluded.branch_name, selected=1, updated_at=excluded.updated_at",
                    (aid, key, name, ts),
                )
        c.execute("UPDATE jobs SET status='queued', finished_at=NULL WHERE id=?", (job_id,))
        return True


def known_branches(account_id: int) -> list:
    """Kandidat checkbox di Job Baru: katalog account_branches, fallback job_branches lama."""
    rows = list_account_branches(account_id)
    if rows:
        return rows
    with conn() as c:
        return c.execute(
            "SELECT b.branch_key, b.branch_name, 1 AS selected FROM job_branches b "
            "JOIN jobs j ON j.id=b.job_id WHERE j.account_id=? "
            "GROUP BY b.branch_key ORDER BY MAX(b.id) DESC",
            (account_id,),
        ).fetchall()


def get_session_token(account_id: int):
    with conn() as c:
        r = c.execute("SELECT token_enc FROM sessions WHERE account_id=?", (account_id,)).fetchone()
    return r["token_enc"] if r else None


def save_session_token(account_id: int, token_enc: bytes) -> None:
    ts = now()
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE account_id=?", (account_id,))
        c.execute("INSERT INTO sessions(account_id,token_enc,updated_at) VALUES(?,?,?)",
                  (account_id, token_enc, ts))


def delete_session_token(account_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE account_id=?", (account_id,))


# ---------- schedules (interval menit per akun) ----------

def get_schedule(account_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM schedules WHERE account_id=?", (account_id,)).fetchone()


def list_schedules() -> list:
    """Semua akun + jadwalnya (LEFT JOIN; default nonaktif tiap 60 menit bila belum ada baris)."""
    with conn() as c:
        return c.execute(
            "SELECT a.id AS account_id, a.label, a.pos_code, a.username, a.ftp_auto,"
            " COALESCE(s.enabled, 0) AS enabled, COALESCE(s.interval_minutes, 60) AS interval_minutes,"
            " s.last_run_at,"
            " (SELECT COUNT(*) FROM account_branches ab WHERE ab.account_id = a.id) AS branch_total,"
            " (SELECT COUNT(*) FROM account_branches ab WHERE ab.account_id = a.id AND ab.selected = 1) AS branch_selected,"
            " (SELECT j.id FROM jobs j WHERE j.account_id = a.id AND j.status = 'awaiting_branches'"
            "  ORDER BY j.id DESC LIMIT 1) AS awaiting_job_id"
            " FROM accounts a LEFT JOIN schedules s ON s.account_id = a.id"
            " ORDER BY a.pos_code, a.label").fetchall()


def upsert_schedule(account_id: int, enabled: bool, interval_minutes: int) -> None:
    ts = now()
    with conn() as c:
        c.execute(
            "INSERT INTO schedules(account_id,enabled,interval_minutes,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled,"
            " interval_minutes=excluded.interval_minutes, updated_at=excluded.updated_at",
            (account_id, int(enabled), interval_minutes, ts))



def bulk_set_schedule(enabled: Optional[bool] = None, pos_code: str = None,
                      interval_minutes: Optional[int] = None) -> int:
    """Ubah status enabled dan/atau interval_minutes untuk semua akun (pos_code None) atau satu POS.
    Field yang None dipertahankan (akun belum punya baris -> enabled=0, interval=60).
    Return jumlah akun terdampak."""
    if enabled is None and interval_minutes is None:
        return 0
    ts = now()
    with conn() as c:
        if pos_code:
            ids = [r["id"] for r in c.execute("SELECT id FROM accounts WHERE pos_code=?", (pos_code,))]
        else:
            ids = [r["id"] for r in c.execute("SELECT id FROM accounts")]
        for aid in ids:
            if enabled is not None and interval_minutes is not None:
                c.execute(
                    "INSERT INTO schedules(account_id,enabled,interval_minutes,updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled,"
                    " interval_minutes=excluded.interval_minutes, updated_at=excluded.updated_at",
                    (aid, int(enabled), interval_minutes, ts))
            elif enabled is not None:
                c.execute(
                    "INSERT INTO schedules(account_id,enabled,interval_minutes,updated_at) VALUES(?,?,60,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at",
                    (aid, int(enabled), ts))
            else:
                c.execute(
                    "INSERT INTO schedules(account_id,enabled,interval_minutes,updated_at) VALUES(?,0,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET interval_minutes=excluded.interval_minutes,"
                    " updated_at=excluded.updated_at",
                    (aid, interval_minutes, ts))
    return len(ids)


def mark_schedule_run(account_id: int, run_at: str) -> None:
    ts = now()
    with conn() as c:
        c.execute("UPDATE schedules SET last_run_at=?, updated_at=? WHERE account_id=?",
                  (run_at, ts, account_id))


def account_busy(account_id: int) -> bool:
    """Saran A: ada job aktif -> jangan menumpuk antrian."""
    with conn() as c:
        return c.execute(
            "SELECT 1 FROM jobs WHERE account_id=? AND status IN ('queued','running','waiting_user') LIMIT 1",
            (account_id,)).fetchone() is not None


def last_job_auth_failed(account_id: int) -> bool:
    """Saran C: job terbaru gagal auth -> tahan jadwal sampai retry/manual (cegah lockout)."""
    with conn() as c:
        j = c.execute("SELECT id, status, error FROM jobs WHERE account_id=? ORDER BY id DESC LIMIT 1",
                      (account_id,)).fetchone()
        if j is None or j["status"] != "failed":
            return False
        if (j["error"] or "").startswith("[auth]"):
            return True
        return c.execute("SELECT 1 FROM job_branches WHERE job_id=? AND error LIKE '[auth]%' LIMIT 1",
                         (j["id"],)).fetchone() is not None


def last_job_range(account_id: int):
    """Rentang (date_from, date_to) job terbaru akun — dipakai form Job Baru manual.
    None bila akun belum punya job."""
    with conn() as c:
        j = c.execute("SELECT date_from, date_to FROM jobs WHERE account_id=? "
                      "ORDER BY id DESC LIMIT 1", (account_id,)).fetchone()
    return (j["date_from"], j["date_to"]) if j else None


def last_job_branches(account_id: int) -> list:
    """Cabang (key, name) dari job terbaru akun — scheduler memakai ulang pilihan cabang
    job terakhir, bukan auto-fetch semua. [] bila akun belum punya job / job tanpa cabang."""
    with conn() as c:
        j = c.execute("SELECT id FROM jobs WHERE account_id=? ORDER BY id DESC LIMIT 1",
                      (account_id,)).fetchone()
        if j is None:
            return []
        return [(r["branch_key"], r["branch_name"]) for r in c.execute(
            "SELECT branch_key, branch_name FROM job_branches WHERE job_id=? ORDER BY id",
            (j["id"],)).fetchall()]


# ---------- FTP (T26: upload otomatis Excel per job) ----------

def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with conn() as c:
        r = c.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r is not None else default


def set_setting(key: str, value: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now()))


def get_ftp_settings():
    with conn() as c:
        return c.execute("SELECT * FROM ftp_settings WHERE id=1").fetchone()


def set_ftp_settings(host: str, port: int, username: str,
                     password_enc: Optional[bytes] = None) -> None:
    """password_enc None = pertahankan password lama (write-only, pola akun)."""
    ts = now()
    with conn() as c:
        old = c.execute("SELECT password_enc FROM ftp_settings WHERE id=1").fetchone()
        enc = password_enc if password_enc is not None else (old["password_enc"] if old else None)
        c.execute(
            "INSERT INTO ftp_settings(id,host,port,username,password_enc,updated_at) VALUES(1,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET host=excluded.host, port=excluded.port,"
            " username=excluded.username, password_enc=excluded.password_enc, updated_at=excluded.updated_at",
            (host, port, username, enc, ts))


def ftp_configured() -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM ftp_settings WHERE id=1 AND host!='' "
                         "AND password_enc IS NOT NULL").fetchone() is not None


def set_account_ftp_auto(account_id: int, enabled: bool) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET ftp_auto=?, updated_at=? WHERE id=?",
                  (int(enabled), now(), account_id))


def set_job_auto_upload(job_id: int, enabled: bool) -> None:
    with conn() as c:
        c.execute("UPDATE jobs SET auto_upload=? WHERE id=?", (int(enabled), job_id))


def get_upload(job_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM job_uploads WHERE job_id=?", (job_id,)).fetchone()


def request_upload(job_id: int) -> None:
    """Kirim/kirim ulang manual: pending, reset attempt + backoff (abaikan flag auto)."""
    ts = now()
    with conn() as c:
        c.execute("INSERT INTO job_uploads(job_id,status,updated_at) VALUES(?,'pending',?) "
                  "ON CONFLICT(job_id) DO UPDATE SET status='pending', attempts=0,"
                  " next_retry_at=NULL, error='', updated_at=excluded.updated_at "
                  "WHERE job_uploads.status!='uploading'", (job_id, ts))


def cancel_upload(job_id: int) -> None:
    """Batalkan kirim otomatis yang belum mulai/tertunda; baris manual pending dibuang."""
    with conn() as c:
        c.execute("DELETE FROM job_uploads WHERE job_id=? AND status IN ('pending','failed')",
                  (job_id,))


def claim_upload(job_id: int) -> bool:
    """Klaim slot upload (pending/failed/baru) -> uploading. False bila sudah dipegang."""
    ts = now()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO job_uploads(job_id,status,updated_at) VALUES(?,'uploading',?) "
            "ON CONFLICT(job_id) DO UPDATE SET status='uploading', updated_at=excluded.updated_at "
            "WHERE job_uploads.status!='uploading'", (job_id, ts))
        return cur.rowcount > 0


def finish_upload(job_id: int, ok: bool, remote_path: str = None, size_bytes: int = None,
                  error: str = None, retry_at: str = None) -> None:
    ts = now()
    with conn() as c:
        if ok:
            c.execute("UPDATE job_uploads SET status='done', remote_path=?, size_bytes=?,"
                      " error='', attempts=attempts+1, next_retry_at=NULL, uploaded_at=?,"
                      " updated_at=? WHERE job_id=?",
                      (remote_path, size_bytes, ts, ts, job_id))
        else:
            c.execute("UPDATE job_uploads SET status='failed', error=?, attempts=attempts+1,"
                      " next_retry_at=?, updated_at=? WHERE job_id=?",
                      (error, retry_at, ts, job_id))


def upload_candidates(now_iso: str) -> list:
    """Job terminal yang perlu dikirim: auto belum pernah, gagal retryable jatuh tempo,
    manual pending, atau job selesai lagi setelah upload terakhir (partial -> done)."""
    with conn() as c:
        rows = c.execute(
            "SELECT j.id FROM jobs j LEFT JOIN job_uploads u ON u.job_id=j.id "
            "WHERE j.status IN ('done','partial') AND ("
            " u.status='pending'"
            " OR (j.auto_upload=1 AND u.job_id IS NULL)"
            " OR (j.auto_upload=1 AND u.status='failed' AND u.attempts<5"
            "     AND u.error NOT LIKE '[auth]%' AND u.error NOT LIKE '[ftp]%'"
            "     AND (u.next_retry_at IS NULL OR u.next_retry_at<=?))"
            " OR (j.auto_upload=1 AND u.status='done' AND j.finished_at>u.uploaded_at))",
            (now_iso,)).fetchall()
        return [r["id"] for r in rows]


def reset_uploading() -> int:
    """Upload terputus saat app mati -> pending (pola recover_interrupted E5)."""
    with conn() as c:
        cur = c.execute("UPDATE job_uploads SET status='pending', updated_at=? "
                        "WHERE status='uploading'", (now(),))
        return cur.rowcount


def list_uploads(q: str = "", page: int = 1, page_size: int = 15) -> dict:
    """Riwayat upload FTP dengan pencarian & paginasi server-side."""
    q = (q or "").strip()
    where, vals = [], []
    if q:
        where.append(
            "(a.label LIKE ? OR a.username LIKE ? OR j.pos_code LIKE ? "
            "OR COALESCE(u.remote_path, '') LIKE ? OR u.status LIKE ? "
            "OR j.date_from LIKE ? OR j.date_to LIKE ? OR CAST(u.job_id AS TEXT) LIKE ?)"
        )
        vals += [f"%{q}%"] * 8
    w = ("WHERE " + " AND ".join(where)) if where else ""
    base_from = "FROM job_uploads u JOIN jobs j ON j.id=u.job_id JOIN accounts a ON a.id=j.account_id"
    with conn() as c:
        total = c.execute(f"SELECT COUNT(*) n {base_from} {w}", vals).fetchone()["n"]
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, pages))
        rows = c.execute(
            f"SELECT u.*, j.pos_code, j.date_from, j.date_to, j.status AS job_status,"
            f" a.label AS account_label, a.username AS account_username "
            f"{base_from} {w} ORDER BY u.updated_at DESC, u.job_id DESC LIMIT ? OFFSET ?",
            vals + [page_size, (page - 1) * page_size],
        ).fetchall()
    return {"rows": rows, "total": total, "page": page, "pages": pages,
            "page_size": page_size, "q": q}


# ================= Event notifikasi error (popup pojok kanan bawah) =================

def record_error_event(kind: str, job_id: Optional[int], pos_code: str, account_label: str,
                       stage: str, code: str, summary: str) -> int:
    ts = now()
    with _write_lock, conn() as c:
        cur = c.execute(
            "INSERT INTO error_events(kind,job_id,pos_code,account_label,stage,code,summary,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (kind, job_id, pos_code or "", account_label or "", stage or "", code or "unknown",
             (summary or "")[:400], ts),
        )
        return cur.lastrowid


def latest_error_event_id() -> int:
    with conn() as c:
        r = c.execute("SELECT COALESCE(MAX(id), 0) m FROM error_events").fetchone()
        return int(r["m"]) if r is not None else 0


def list_error_events_after(after_id: int, limit: int = 5) -> list:
    with conn() as c:
        return c.execute(
            "SELECT * FROM error_events WHERE id>? ORDER BY id ASC LIMIT ?",
            (int(after_id), int(limit)),
        ).fetchall()