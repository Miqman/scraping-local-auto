"""T26: acceptance upload FTP otomatis — bukti observable terhadap server FTP nyata.
App dijalankan sebagai subprocess (pola scripts/acceptance.py); data terisolasi di
data-acceptance-ftp/. Remote diverifikasi via SIZE/LIST; file probe dibersihkan.
Pakai: python scripts/acceptance_ftp.py  (port 8766 bebas; kredensial via env
SLA_FTP_HOST/SLA_FTP_PORT/SLA_FTP_USER/SLA_FTP_PASS — tidak di-hardcode).
"""
import http.cookiejar
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data-acceptance-ftp"
os.environ["SLA_DATA_DIR"] = str(DATA)
os.environ["SLA_PORT"] = os.environ.get("SLA_FTP_ACC_PORT", "8766")
DATA.mkdir(parents=True, exist_ok=True)

BASE = "http://127.0.0.1:" + os.environ["SLA_PORT"]
HOST = os.environ.get("SLA_FTP_HOST", "149.129.237.207")
PORT = int(os.environ.get("SLA_FTP_PORT", "21"))
USER = os.environ.get("SLA_FTP_USER", "local-scraping")
PASS = os.environ.get("SLA_FTP_PASS", "")
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(time.strftime("%H:%M:%S ") + ("PASS " if ok else "FAIL ") + name +
          (f" — {detail}" if detail else ""), flush=True)


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf = None

    def req(self, method, path, data=None, csrf=True):
        body, hdrs = None, {}
        if data is not None:
            if csrf and self.csrf:
                data = dict(data, csrf_token=self.csrf)
            body = urllib.parse.urlencode(data, doseq=True).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if csrf and self.csrf and method != "GET":
            hdrs["X-CSRF-Token"] = self.csrf
        r = urllib.request.Request(BASE + path, data=body, headers=hdrs, method=method)
        try:
            resp = self.op.open(r, timeout=90)
        except urllib.error.HTTPError as e:
            resp = e
        raw = resp.read()
        if self.csrf is None:
            for ck in self.jar:
                if ck.name == "sla_csrf":
                    self.csrf = ck.value
        return resp.status, raw, resp.headers

    def get(self, path):
        return self.req("GET", path)

    def post(self, path, data=None, **kw):
        return self.req("POST", path, data=data or {}, **kw)


def q(sql, args=()):
    c = sqlite3.connect(DATA / "app.db", timeout=30)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def ex(sql, args=()):
    c = sqlite3.connect(DATA / "app.db", timeout=30)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def wait(fn, want, timeout=120):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last in want:
            return last
        time.sleep(0.5)
    return last


def start_app():
    dbg = open(DATA / "app-debug.log", "ab")
    p = subprocess.Popen([sys.executable, "-m", "app"], cwd=ROOT, env=dict(os.environ),
                         stdout=dbg, stderr=dbg)
    for _ in range(80):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=2)
            return p
        except Exception:
            time.sleep(0.5)
    p.kill()
    raise RuntimeError("app tidak mau start")


def kill_app(p):
    p.terminate()
    try:
        p.wait(timeout=8)
    except subprocess.TimeoutExpired:
        p.kill()


def remote():
    from app import ftp
    return ftp.connect(HOST, PORT, USER, PASS)


def remote_size(path):
    f = remote()
    try:
        return f.size(path)
    except Exception:
        return None
    finally:
        try:
            f.quit()
        except Exception:
            pass


def remote_cleanup(paths, dirs):
    f = remote()
    try:
        for p in paths:
            try:
                f.delete(p)
            except Exception:
                pass
        for d in dirs:
            try:
                f.rmd(d)
            except Exception:
                pass
    finally:
        try:
            f.quit()
        except Exception:
            pass


def new_job(cl, aid, auto=True, branches=("demo-pusat|Cabang Pusat",)):
    d = (date.today() - timedelta(days=1)).isoformat()
    form = {"account_id": aid, "date_from": d, "date_to": d, "branches": list(branches)}
    if auto:
        form["auto_upload"] = "1"
    st, _, hdr = cl.post("/jobs", form)
    loc = hdr.get("HX-Redirect", "")
    return int(loc.rsplit("/", 1)[-1]) if loc else 0


def job_status(jid):
    r = q("SELECT status FROM jobs WHERE id=?", (jid,))
    return r[0]["status"] if r else None


def wait_job(cl, jid, timeout=240):
    """Tunggu job terminal; loloskan gate login demo (pola scripts/acceptance.py W2)."""
    end = time.time() + timeout
    solved = False
    while time.time() < end:
        s = job_status(jid)
        if s in ("done", "partial", "failed"):
            return s
        if s == "waiting_user" and not solved:
            cl.post("/demo-pos/solve")  # model: user menyelesaikan captcha
            solved = True
        time.sleep(0.4)
    return job_status(jid)


def upload_row(jid):
    r = q("SELECT * FROM job_uploads WHERE job_id=?", (jid,))
    return r[0] if r else None


def main():
    if not PASS:
        print("SLA_FTP_PASS belum diset — acceptance live butuh kredensial via env.")
        return 2
    from app import crypto, db, export, ftp

    cl = Client()
    p = start_app()
    remote_paths, remote_dirs = [], []
    try:
        cl.post("/demo-pos/reset")
        st, body, _ = cl.get("/ftp")
        check("halaman /ftp 200", st == 200)
        st, _, _ = cl.post("/ftp", {"host": HOST, "port": PORT, "username": USER,
                                    "password": PASS}, csrf=False)
        check("POST /ftp tanpa CSRF 403", st == 403)
        st, _, _ = cl.post("/ftp", {"host": HOST, "port": PORT, "username": USER,
                                    "password": PASS})
        check("POST /ftp simpan config", st == 200)
        s = q("SELECT * FROM ftp_settings WHERE id=1")[0]
        check("password FTP terenkripsi (bukan plaintext)",
              s["password_enc"] is not None and PASS.encode() not in s["password_enc"])
        check("decrypt roundtrip", crypto.decrypt(s["password_enc"]) == PASS)
        st, _, _ = cl.post("/ftp/test", {})
        check("POST /ftp/test koneksi nyata", st == 200)

        st, body, _ = cl.get("/jobs/new")
        check("Job Baru memuat checkbox auto_upload", st == 200 and b"auto_upload" in body)

        # akun demo + default ftp_auto per akun
        st, _, _ = cl.post("/accounts", {"pos_code": "demo", "label": "FTP Acc",
                                         "username": "operator", "password": "demo1234"})
        aid = q("SELECT id FROM accounts WHERE label='FTP Acc'")[0]["id"]
        st, _, _ = cl.post(f"/accounts/{aid}/ftp-auto", {"enabled": "1"})
        check("toggle ftp_auto akun", st == 200 and
              q("SELECT ftp_auto FROM accounts WHERE id=?", (aid,))[0]["ftp_auto"] == 1)

        # A: job auto -> terkirim tanpa klik; folder /demo/{username tersanitasi}/
        jid = new_job(cl, aid)
        st = wait_job(cl, jid)
        check("job demo selesai", st == "done", f"status={st}")
        u = wait(lambda: (upload_row(jid) or {}).get("status"), ("done", "failed"), timeout=120)
        u = upload_row(jid)
        check("upload otomatis done tanpa klik", u and u["status"] == "done",
              f"{u['status'] if u else 'tanpa baris'} err={u['error'] if u else ''}")
        if u and u["status"] == "done":
            rp = u["remote_path"]
            remote_paths.append(rp)
            remote_dirs += ["/demo/operator", "/demo"]
            local = export.export_filename(db.get_job(jid))
            remote_name = export.ftp_filename(db.get_job(jid))
            check("folder sesuai pos + username tersanitasi",
                  rp.startswith("/demo/operator/") and rp.endswith(remote_name), rp)
            check("SIZE remote cocok & tidak menumpuk file di data/exports",
                  remote_size(rp) == u["size_bytes"] and u["size_bytes"] > 0 and
                  not (DATA / "exports" / local).exists())

        # B: jangan kirim sebelum tick sempat mengangkut -> tidak ada upload
        jid2 = new_job(cl, aid)
        wait_job(cl, jid2)
        st, _, _ = cl.post(f"/jobs/{jid2}/upload-cancel", {})  # segera setelah terminal
        time.sleep(20)  # > 1 tick uploader
        u2x = upload_row(jid2)
        check("Jangan kirim membatalkan upload otomatis",
              (u2x is None or u2x["status"] == "uploading") and
              q("SELECT auto_upload FROM jobs WHERE id=?", (jid2,))[0]["auto_upload"] == 0,
              f"row={u2x['status'] if u2x else None}")
        if u2x is not None:  # balapan kalah: upload terlanjur jalan -> tunggu lalu bersihkan
            wait(lambda: (upload_row(jid2) or {}).get("status"), ("done", "failed"), timeout=120)
            if upload_row(jid2) and upload_row(jid2)["remote_path"]:
                remote_paths.append(upload_row(jid2)["remote_path"])

        # C: kirim manual mengabaikan flag auto
        st, _, _ = cl.post(f"/jobs/{jid2}/upload", {})
        u2 = wait(lambda: (upload_row(jid2) or {}).get("status"), ("done", "failed"), timeout=120)
        check("kirim manual sukses walau auto off", u2 == "done")
        if upload_row(jid2) and upload_row(jid2)["remote_path"]:
            remote_paths.append(upload_row(jid2)["remote_path"])

        # D: kirim ulang = overwrite nama sama, SIZE tetap cocok
        st, _, _ = cl.post(f"/jobs/{jid2}/upload", {})
        u2b = wait(lambda: (upload_row(jid2) or {}).get("status"), ("done", "failed"), timeout=120)
        check("kirim ulang idempotent", u2b == "done" and
              remote_size(upload_row(jid2)["remote_path"]) == upload_row(jid2)["size_bytes"])

        # E: job partial (1 cabang gagal) tetap terkirim
        jid3 = new_job(cl, aid, branches=("demo-pusat|Cabang Pusat", "demo-bandara|Cabang Bandara"))
        st3 = wait_job(cl, jid3)
        u3 = wait(lambda: (upload_row(jid3) or {}).get("status"), ("done", "failed"), timeout=120)
        check("job partial ikut terkirim", st3 == "partial" and u3 == "done", f"job={st3}")
        if upload_row(jid3) and upload_row(jid3)["remote_path"]:
            remote_paths.append(upload_row(jid3)["remote_path"])

        # F: password salah -> [auth], tanpa auto-retry
        st, _, _ = cl.post("/ftp", {"host": HOST, "port": PORT, "username": USER,
                                    "password": "salah-total"})
        jid4 = new_job(cl, aid)
        wait_job(cl, jid4)
        u4 = wait(lambda: (upload_row(jid4) or {}).get("status"), ("done", "failed"), timeout=120)
        u4 = upload_row(jid4)
        check("password salah -> failed [auth]", u4 and u4["status"] == "failed" and
              (u4["error"] or "").startswith("[auth]"), u4["error"] if u4 else "")
        att = u4["attempts"] if u4 else 0
        time.sleep(20)
        u4 = upload_row(jid4)
        check("auth tanpa auto-retry", u4["attempts"] == att and u4["next_retry_at"] is None)
        check("password tidak bocor di error", "salah-total" not in (u4["error"] or ""))

        # G: host mati -> [network] + backoff; lalu pulih setelah config dibetulkan
        st, _, _ = cl.post("/ftp", {"host": HOST, "port": "2121", "username": USER,
                                    "password": PASS})
        jid5 = new_job(cl, aid)
        wait_job(cl, jid5)
        u5 = wait(lambda: (upload_row(jid5) or {}).get("status"), ("failed",), timeout=120)
        u5 = upload_row(jid5)
        check("FTP mati -> failed [network] + retry terjadwal", u5 and
              (u5["error"] or "").startswith("[network]") and u5["next_retry_at"],
              u5["error"] if u5 else "")
        st, _, _ = cl.post("/ftp", {"host": HOST, "port": PORT, "username": USER,
                                    "password": PASS})
        ex("UPDATE job_uploads SET next_retry_at='2000-01-01T00:00:00Z' WHERE job_id=?", (jid5,))
        u5 = wait(lambda: (upload_row(jid5) or {}).get("status"), ("done",), timeout=120)
        check("retry otomatis sukses setelah FTP pulih", u5 == "done")
        if upload_row(jid5) and upload_row(jid5)["remote_path"]:
            remote_paths.append(upload_row(jid5)["remote_path"])

        # H: restart app saat upload aktif -> uploading dipulihkan pending lalu selesai (E5 pola)
        jid6 = new_job(cl, aid)
        wait_job(cl, jid6)
        st, _, _ = cl.post(f"/jobs/{jid6}/upload", {})
        end = time.time() + 20
        while time.time() < end and (upload_row(jid6) or {}).get("status") != "uploading":
            time.sleep(0.05)
        kill_app(p)  # matikan app; baris uploading mungkin tertinggal (race sengaja)
        ex("INSERT INTO job_uploads(job_id,status,updated_at) VALUES(?,'uploading','2026-01-01T00:00:00Z') "
           "ON CONFLICT(job_id) DO UPDATE SET status='uploading'", (jid6,))
        p = start_app()
        u6 = wait(lambda: (upload_row(jid6) or {}).get("status"), ("done", "failed"), timeout=120)
        check("restart: uploading -> pending -> done", u6 == "done")
        if upload_row(jid6) and upload_row(jid6)["remote_path"]:
            remote_paths.append(upload_row(jid6)["remote_path"])

        # I: scheduler memakai default akun (ftp_auto)
        st, _, _ = cl.post(f"/accounts/{aid}/schedule", {"enabled": "1", "interval_minutes": "1"})
        n_before = q("SELECT COUNT(*) n FROM jobs WHERE account_id=?", (aid,))[0]["n"]
        end = time.time() + 90
        made = None
        while time.time() < end and made is None:
            rows = q("SELECT id, auto_upload FROM jobs WHERE account_id=? ORDER BY id DESC LIMIT 1", (aid,))
            if rows and q("SELECT COUNT(*) n FROM jobs WHERE account_id=?", (aid,))[0]["n"] > n_before:
                made = rows[0]
            time.sleep(2)
        check("job terjadwal dibuat", made is not None)
        check("job terjadwal mewarisi ftp_auto akun", made is not None and made["auto_upload"] == 1)
        if made:
            wait_job(cl, made["id"], timeout=180)
            wait(lambda: (upload_row(made["id"]) or {}).get("status"), ("done", "failed"), timeout=180)
            uu = upload_row(made["id"])
            if uu and uu["remote_path"]:
                remote_paths.append(uu["remote_path"])
        cl.post(f"/accounts/{aid}/schedule", {"enabled": "0", "interval_minutes": "60"})

        # J: riwayat + redaction log
        st, body, _ = cl.get("/partials/ftp-history")
        check("riwayat upload tampil", st == 200 and b"/demo/operator/" in body)
        log = (DATA / "app-debug.log").read_text(errors="replace")
        check("password tidak bocor di log", PASS not in log and "salah-total" not in log)
    finally:
        kill_app(p)
        remote_cleanup(remote_paths, remote_dirs)
        # bersihkan browser milik profil run ini (pola acceptance.py: jangan kunci profil)
        pats = sorted({f"*{d}{os.sep}profiles{os.sep}account_*" for d in (str(DATA), str(DATA.resolve()))})
        ps = ("Get-CimInstance Win32_Process | Where-Object { " +
              " -or ".join(f"$_.CommandLine -like '{p}'" for p in pats) +
              " } | Select-Object -ExpandProperty ProcessId")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=30).stdout
            for pid in out.split():
                if pid.strip().isdigit():
                    subprocess.run(["taskkill", "/F", "/PID", pid.strip()], capture_output=True)
        except Exception:
            pass

    fails = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())