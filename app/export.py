"""T12: Export Excel streaming (E13) dari raw_json — presisi uang exact (W4).
xlsxwriter constant_memory + baca DB per batch; nama file E12; idempotent.
"""
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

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


def _money_cols(keys: list) -> set:
    return {k for k in keys if any(h in k.lower() for h in MONEY_HINTS)}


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

    wb = xlsxwriter.Workbook(str(path), {"constant_memory": True, "strings_to_numbers": False})
    # E12 idempotent: timestamp dokumen tetap dari job, bukan now()
    created = datetime.strptime(job["created_at"], "%Y-%m-%dT%H:%M:%SZ")
    wb.set_properties({"created": created, "title": f"Job {job_id} {job['pos_code']}"})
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

    # Pass 2: tulis streaming per batch dari DB
    ri = 1
    for r in db.iter_transaction_batches(job_id, BATCH):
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
    print("export self_check ok")


if __name__ == "__main__":
    _self_check()