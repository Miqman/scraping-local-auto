"""Validasi file plugin POS sebelum dikirim ke user — memangkas bukti berulang.

Pakai:
    python scripts/validate_plugin.py <file.py>            # uji dev (cepat): kontrak + load + self-check
    python scripts/validate_plugin.py <file.py> --frozen   # + uji di exe PyInstaller beku (risiko distribusi)

Yang dibuktikan (jalur yang sama dengan app saat user mengimport):
    1. Kontrak plugin (AST): PLUGIN_API cocok, tepat satu subclass Crawler, pos_code unik, import absolut.
    2. Load + instantiate lewat app.plugins.import_bytes (jalur import sungguhan).
    3. _self_check() modul bila ada.
    4. --frozen: POST /plugins/import ke sidecar beku -> 200 + pos_code terdaftar + muncul di Job Baru.
Gagal = exit 1 dengan pesan jelas; lulus = exit 0. Tidak menyentuh data/app.db asli (pakai direktori sementara).
"""
import argparse
import http.client
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def validate_dev(path: Path) -> str:
    os.environ["SLA_DATA_DIR"] = tempfile.mkdtemp(prefix="plugin-validate-")
    from app import plugins
    import crawlers

    entry = plugins.import_bytes(path.read_bytes())  # ValueError bila kontrak/load gagal
    print(f"[dev] kontrak + load OK: {entry['code']} ({entry['name']}) v{entry['version']} API {entry['api']}")
    c = crawlers.get_crawler(entry["code"])
    for m in ("login", "list_branches", "scrape_branch"):
        if not callable(getattr(c, m, None)):
            raise AssertionError(f"method wajib '{m}' hilang/tidak callable")
    mod = sys.modules.get(f"sla_plugin_{entry['code']}")
    sc = getattr(mod, "_self_check", None)
    if callable(sc):
        sc()
        print("[dev] _self_check OK")
    else:
        print("[dev] (tanpa _self_check — disarankan menambahkannya)")
    plugins.delete(entry["code"])
    return entry["code"]


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _req(port, method, path, body=None, headers=None, cookie=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    h = dict(headers or {})
    if cookie:
        h["Cookie"] = cookie
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    cookies = [v for k, v in r.getheaders() if k.lower() == "set-cookie"]
    hx = [v for k, v in r.getheaders() if k.lower() == "hx-trigger"]
    c.close()
    return r.status, data, cookies, hx


def validate_frozen(path: Path, code: str) -> None:
    exe = ROOT / "sidecar" / "dist" / "sla-sidecar" / "sla-sidecar.exe"
    if not exe.exists():
        raise AssertionError("sidecar beku belum ada — jalankan 'python scripts/build_sidecar.py' dulu")
    port = _free_port()
    env = dict(os.environ, SLA_DATA_DIR=tempfile.mkdtemp(prefix="plugin-frozen-"),
               SLA_PORT=str(port), SLA_HEADLESS="1",
               SLA_CAMOUFOX_DIR=str(ROOT / "vendor" / "camoufox"))
    log = open(ROOT / "data" / "debug" / "plugin-frozen.log", "w")
    proc = subprocess.Popen([str(exe)], env=env, stdout=log, stderr=log)
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                st, _, _, _ = _req(port, "GET", "/healthz")
                if st == 200:
                    break
            except OSError:
                pass
            if proc.poll() is not None:
                raise AssertionError(f"sidecar beku mati saat startup (exit {proc.returncode}) — lihat data/debug/plugin-frozen.log")
            time.sleep(1)
        else:
            raise AssertionError("sidecar beku tidak sehat dalam 90 detik")

        _, _, cookies, _ = _req(port, "GET", "/plugins")
        cookie = cookies[0].split(";")[0]
        csrf = cookie.split("=", 1)[1]
        b = uuid.uuid4().hex
        payload = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                   f"Content-Type: text/x-python\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{b}--\r\n".encode()
        st, body, _, hx = _req(port, "POST", "/plugins/import", payload,
                               {"Content-Type": f"multipart/form-data; boundary={b}", "X-CSRF-Token": csrf}, cookie)
        if st != 200 or code.encode() not in body:
            raise AssertionError(f"import beku gagal (HTTP {st}): {body[:300]!r}")
        print(f"[frozen] import OK (HTTP 200, toast: {'ada' if hx else 'TANPA'})")
        st, body, _, _ = _req(port, "GET", "/jobs/new", cookie=cookie)
        if code.encode() not in body:
            raise AssertionError("pos_code tidak muncul di dropdown Job Baru (exe beku)")
        print("[frozen] muncul di Job Baru OK")
        _req(port, "POST", f"/plugins/{code}/delete", b"", {"X-CSRF-Token": csrf}, cookie)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Validasi file plugin POS (dev + opsional exe beku)")
    ap.add_argument("file", help="path file plugin .py")
    ap.add_argument("--frozen", action="store_true", help="juga uji import di exe PyInstaller beku")
    args = ap.parse_args()
    path = Path(args.file).resolve()
    if not path.exists():
        print(f"FAIL: file tidak ada: {path}")
        return 1
    try:
        code = validate_dev(path)
        if args.frozen:
            validate_frozen(path, code)
    except Exception as exc:
        print(f"FAIL: {exc}")
        return 1
    print(f"PASS: {path.name} siap dikirim ke user (pos_code={code})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
