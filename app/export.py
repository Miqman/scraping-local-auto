"""T12: Export Excel streaming (E13) dari raw_json — presisi uang exact (W4).
xlsxwriter constant_memory + baca DB per batch; nama file E12; idempotent.
"""
import itertools
import json
import re
import tempfile
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

import xlsxwriter

from . import db
from .paths import exports_dir

STANDARD_COLS = ["trx_id", "trx_date", "branch_name"]
MONEY_HINTS = ("total", "price", "tax", "amount", "grand", "subtotal", "diskon", "discount")
BATCH = 500
MAX_BRANCH_LEN = 40
MULTI_BRANCH_LABEL = "multiple_branch"


def _safe(part: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", part).strip("_") or "x"


def _branch_part(job, branches=None) -> str:
    """Segmen cabang untuk nama file: 1 cabang -> branch_name (fallback account_label bila
    generik 'all'/kosong), >1 cabang -> 'multiple_branch', 0 cabang -> account_label."""
    if branches is None:
        branches = db.get_branches(job["id"])
    if len(branches) > 1:
        return MULTI_BRANCH_LABEL
    if len(branches) == 1:
        b = branches[0]
        key = (b["branch_key"] or "").strip().lower()
        name = (b["branch_name"] or "").strip()
        if key != "all" and name:
            part = _safe(name)[:MAX_BRANCH_LEN].rstrip("_-")
            if part:
                return part
    return _safe(job["account_label"])


def export_filename(job, branches=None) -> str:
    return (f"{_safe(job['pos_code'])}_{_branch_part(job, branches)}_"
            f"{job['date_from']}_{job['date_to']}_{job['id']}.xlsx")


def ftp_filename(job, branches=None) -> str:
    """Nama file di download & FTP tanpa _{id} agar tanggal sama menimpa file lama."""
    span = (job["date_from"] if job["date_from"] == job["date_to"]
            else f"{job['date_from']}_{job['date_to']}")
    return f"{_safe(job['pos_code'])}_{_branch_part(job, branches)}_{span}.xlsx"


def iter_dates(date_from: str, date_to: str) -> List[str]:
    start = date.fromisoformat(date_from)
    end = date.fromisoformat(date_to)
    days, cur = [], start
    while cur <= end:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def is_daily_split(job) -> bool:
    """True bila job memilih mode pisah per hari DAN rentang lebih dari 1 hari."""
    keys = job.keys() if hasattr(job, "keys") else ()
    split = bool(job["split_daily"]) if "split_daily" in keys else False
    return split and job["date_from"] != job["date_to"]


def daily_filename(job, day: str, branches=None) -> str:
    """Nama file harian identik pola scheduler: {pos}_{cabang}_{YYYY-MM-DD}.xlsx."""
    return f"{_safe(job['pos_code'])}_{_branch_part(job, branches)}_{day}.xlsx"


def zip_filename(job, branches=None) -> str:
    return (f"{_safe(job['pos_code'])}_{_branch_part(job, branches)}_"
            f"{job['date_from']}_{job['date_to']}.zip")


def ftp_daily_summary_path(rdir: str, job, file_count: int, branches=None) -> str:
    """Ringkasan remote_path di job_uploads untuk upload harian multi-file."""
    return (f"{rdir}/{_safe(job['pos_code'])}_{_branch_part(job, branches)}_"
            f"{job['date_from']}..{job['date_to']}.xlsx ({file_count} file)")


def _day_bucket(trx_date: str, date_from: str, date_to: str) -> str:
    s = (trx_date or "").strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        d = m.group(1)
    else:
        m2 = re.match(r"(\d{2})/(\d{2})/(\d{4})", s)
        d = f"{m2.group(3)}-{m2.group(2)}-{m2.group(1)}" if m2 else ""
    return d if (d and date_from <= d <= date_to) else "other"


def _money_cols(keys: list) -> set:
    return {k for k in keys if any(h in k.lower() for h in MONEY_HINTS)}


def _write_workbook(path: Path, job, columns: list, money: set, rows_iter, n_rows: int) -> Path:
    wb = xlsxwriter.Workbook(str(path), {"constant_memory": True, "strings_to_numbers": False})
    # E12 idempotent: timestamp dokumen tetap dari job, bukan now()
    created = datetime.strptime(job["created_at"], "%Y-%m-%dT%H:%M:%SZ")
    wb.set_properties({"created": created, "title": f"Job {job['id']} {job['pos_code']}"})
    ws = wb.add_worksheet("Transaksi")
    header_fmt = wb.add_format({"bold": True, "bg_color": "#F1F5F9", "border": 1,
                                "border_color": "#E2E8F0", "font_name": "Inter"})
    money_fmt = wb.add_format({"num_format": "#,##0.00", "font_name": "Inter"})
    text_fmt = wb.add_format({"font_name": "Inter"})
    ws.set_row(0, 22)
    for ci, col in enumerate(columns):
        ws.write(0, ci, col, header_fmt)
        ws.set_column(ci, ci, 24 if col in money else 18)
    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, n_rows, len(columns) - 1)

    ri = 1
    for r in rows_iter:
        raw = json.loads(r["raw_json"])
        merged = {"trx_id": r["trx_id"], "trx_date": r["trx_date"],
                  "branch_name": r["branch_name"]}
        merged.update(raw)
        for ci, col in enumerate(columns):
            v = merged.get(col, "")
            if col in money and v not in ("", None):
                try:
                    ws.write_number(ri, ci, float(v), money_fmt)
                    continue
                except (TypeError, ValueError):
                    pass
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            ws.write(ri, ci, "" if v is None else str(v), text_fmt)
        ri += 1
    wb.close()
    return path


def export_job(job_id: int, dest: Optional[Path] = None) -> Path:
    job = db.get_job(job_id)
    if job is None:
        raise FileNotFoundError(job_id)
    path = dest if dest is not None else (exports_dir() / export_filename(job))

    # Pass 1: union key raw_json (streaming, tanpa menahan baris di RAM)
    extra_keys = []
    seen = set(STANDARD_COLS)
    n_rows = 0
    for r in db.iter_transaction_batches(job_id, BATCH):
        n_rows += 1
        raw = json.loads(r["raw_json"])
        for k in raw:
            if k not in seen:
                seen.add(k)
                extra_keys.append(k)
    extra_keys.sort()
    columns = STANDARD_COLS + extra_keys
    money = _money_cols(columns)

    # Pass 2: tulis streaming per batch dari DB
    return _write_workbook(path, job, columns, money,
                           db.iter_transaction_batches(job_id, BATCH), n_rows)


def export_job_daily(job_id: int, out_dir: Path, branches=None) -> List[Tuple[str, Path]]:
    """Export 1 file Excel per tanggal dalam [date_from..date_to].
    Tanggal kosong tetap dibuatkan Excel (header lengkap union kolom job).
    Baris tanpa tanggal valid / di luar rentang masuk ke ..._other.xlsx bila ada."""
    job = db.get_job(job_id)
    if job is None:
        raise FileNotFoundError(job_id)
    if branches is None:
        branches = db.get_branches(job_id)
    days = iter_dates(job["date_from"], job["date_to"])

    # Pass 1: union kolom seluruh job + hitung jumlah baris per bucket tanggal
    extra_keys = []
    seen = set(STANDARD_COLS)
    counts = Counter()
    for r in db.iter_transaction_batches(job_id, BATCH):
        counts[_day_bucket(r["trx_date"], job["date_from"], job["date_to"])] += 1
        raw = json.loads(r["raw_json"])
        for k in raw:
            if k not in seen:
                seen.add(k)
                extra_keys.append(k)
    extra_keys.sort()
    columns = STANDARD_COLS + extra_keys
    money = _money_cols(columns)

    # Pass 2: tulis 1 workbook per waktu (streaming terurut tanggal)
    written = {}
    rows_by_date = db.iter_transaction_batches_by_date(
        job_id, job["date_from"], job["date_to"], BATCH
    )
    for bucket, group_iter in itertools.groupby(rows_by_date, key=lambda r: r["day_bucket"]):
        fname = daily_filename(job, bucket, branches)
        fpath = out_dir / fname
        _write_workbook(fpath, job, columns, money, group_iter, counts.get(bucket, 0))
        written[bucket] = (fname, fpath)

    # Tanggal tanpa transaksi -> tetap buat Excel kosong dengan header lengkap
    out = []
    for d in days:
        if d in written:
            out.append(written[d])
        else:
            fname = daily_filename(job, d, branches)
            fpath = out_dir / fname
            _write_workbook(fpath, job, columns, money, (), 0)
            out.append((fname, fpath))
    for bucket in sorted(k for k in written if k not in set(days)):
        out.append(written[bucket])
    return out


def export_job_zip(job_id: int, dest: Path, branches=None) -> Path:
    """Bungkus hasil export harian ke 1 file .zip deterministik (stdlib zipfile)."""
    job = db.get_job(job_id)
    if job is None:
        raise FileNotFoundError(job_id)
    created = datetime.strptime(job["created_at"], "%Y-%m-%dT%H:%M:%SZ")
    zdt = (max(created.year, 1980), created.month, created.day,
           created.hour, created.minute, created.second)
    with tempfile.TemporaryDirectory(prefix="sla-zip-") as td:
        files = export_job_daily(job_id, Path(td), branches=branches)
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname, fpath in files:
                zi = zipfile.ZipInfo(fname, date_time=zdt)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(zi, fpath.read_bytes())
    return dest


def _self_check() -> None:
    import os
    import tempfile
    from . import crypto

    os.environ["SLA_DATA_DIR"] = tempfile.mkdtemp(prefix="sla-export-")
    db.init()
    aid = db.create_account("majoo", "Toko Maju", "user1", crypto.encrypt("p"))
    # 1 cabang normal (1 hari & rentang)
    j1 = db.create_job(aid, "majoo", "2026-12-11", "2026-12-11", [("4821", "Outlet Sudirman")])
    assert ftp_filename(db.get_job(j1)) == "majoo_Outlet_Sudirman_2026-12-11.xlsx"
    j1r = db.create_job(aid, "majoo", "2026-12-01", "2026-12-07", [("4821", "Outlet / Sudirman: #1")])
    assert ftp_filename(db.get_job(j1r)) == "majoo_Outlet_Sudirman_1_2026-12-01_2026-12-07.xlsx"
    # nama panjang > MAX_BRANCH_LEN -> terpotong tanpa trailing _/-
    long_name = "Cabang " + "A" * 60 + " - Selatan"
    j_long = db.create_job(aid, "majoo", "2026-12-11", "2026-12-11", [("9", long_name)])
    fn_long = ftp_filename(db.get_job(j_long))
    seg = fn_long[len("majoo_"):-len("_2026-12-11.xlsx")]
    assert len(seg) <= MAX_BRANCH_LEN and not seg.endswith(("_", "-")), fn_long
    # 1 cabang generik 'all' -> fallback account_label
    aid2 = db.create_account("siberpos", "Warung Jaya", "user2", crypto.encrypt("p"))
    j_all = db.create_job(aid2, "siberpos", "2026-12-11", "2026-12-11", [("all", "Semua Outlet")])
    assert ftp_filename(db.get_job(j_all)) == "siberpos_Warung_Jaya_2026-12-11.xlsx"
    # >1 cabang (termasuk partial: hanya 1 done) -> multiple_branch
    j_multi = db.create_job(aid, "majoo", "2026-12-11", "2026-12-11",
                            [("1", "Cabang A"), ("2", "Cabang B"), ("3", "Cabang C")])
    brs = db.get_branches(j_multi)
    db.set_branch_status(brs[0]["id"], "done")
    db.set_branch_status(brs[1]["id"], "failed", error="[network] err")
    assert ftp_filename(db.get_job(j_multi)) == "majoo_multiple_branch_2026-12-11.xlsx"
    assert export_filename(db.get_job(j_multi)) == f"majoo_multiple_branch_2026-12-11_2026-12-11_{j_multi}.xlsx"
    # 0 cabang -> fallback account_label
    j_empty = db.create_job(aid, "majoo", "2026-12-11", "2026-12-11", [])
    assert ftp_filename(db.get_job(j_empty)) == "majoo_Toko_Maju_2026-12-11.xlsx"
    # E12 idempotent export
    db.upsert_transactions(brs[0]["id"], [{"trx_id": "T1", "trx_date": "2026-12-11", "grand_total": "15000.50"}])
    with tempfile.TemporaryDirectory() as td:
        p1 = export_job(j_multi, Path(td) / "a.xlsx")
        p2 = export_job(j_multi, Path(td) / "b.xlsx")
        assert p1.read_bytes() == p2.read_bytes()

    # Mode pisah per hari: 1 hari -> False; multi-hari -> True + hari kosong tetap dibuat + ZIP idempoten
    j_1d_split = db.create_job(aid, "majoo", "2026-12-11", "2026-12-11",
                               [("4821", "Outlet Sudirman")], split_daily=True)
    assert is_daily_split(db.get_job(j_1d_split)) is False
    j_3d = db.create_job(aid, "majoo", "2026-12-01", "2026-12-03",
                         [("4821", "Outlet Sudirman")], split_daily=True)
    assert is_daily_split(db.get_job(j_3d)) is True
    assert zip_filename(db.get_job(j_3d)) == "majoo_Outlet_Sudirman_2026-12-01_2026-12-03.zip"
    br3 = db.get_branches(j_3d)[0]
    db.upsert_transactions(br3["id"], [
        {"trx_id": "D1", "trx_date": "2026-12-01 09:00:00", "grand_total": "10000", "extra_col": "A"},
        {"trx_id": "D3", "trx_date": "03/12/2026 15:00", "grand_total": "20000"},
        {"trx_id": "DX", "trx_date": "", "grand_total": "500"},
    ])
    with tempfile.TemporaryDirectory() as td:
        files = export_job_daily(j_3d, Path(td))
        names = [n for n, _ in files]
        assert names == [
            "majoo_Outlet_Sudirman_2026-12-01.xlsx",
            "majoo_Outlet_Sudirman_2026-12-02.xlsx",  # hari kosong tetap ada
            "majoo_Outlet_Sudirman_2026-12-03.xlsx",
            "majoo_Outlet_Sudirman_other.xlsx",       # baris tanpa tanggal tidak hilang
        ], names
        # Pastikan file hari kosong (2026-12-02) punya header union kolom (termasuk extra_col)
        with zipfile.ZipFile(files[1][1]) as xzf:
            shared = (xzf.read("xl/sharedStrings.xml").decode("utf-8")
                      if "xl/sharedStrings.xml" in xzf.namelist()
                      else xzf.read("xl/worksheets/sheet1.xml").decode("utf-8"))
            assert "extra_col" in shared and "grand_total" in shared
        z1 = export_job_zip(j_3d, Path(td) / "out1.zip")
        z2 = export_job_zip(j_3d, Path(td) / "out2.zip")
        assert z1.read_bytes() == z2.read_bytes()
        with zipfile.ZipFile(z1) as zf:
            assert zf.namelist() == names
    print("export self_check ok")


if __name__ == "__main__":
    _self_check()