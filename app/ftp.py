"""T26: Klien FTP — EPSV wajib (PASV server membalas IP privat NAT sehingga
data connection ftplib standar mati), timeout 15 detik, klasifikasi error.

Self-check live: `python -m app.ftp --host H --port P --user U --pass P`
(atau env SLA_FTP_HOST/SLA_FTP_PORT/SLA_FTP_USER/SLA_FTP_PASS). Kredensial
hanya lewat arg/env — tidak pernah disimpan di kode ini.
"""
import ftplib
import re
from pathlib import Path

TIMEOUT_S = 15


class FtpError(Exception):
    """Error FTP terklasifikasi: code in {"auth","network","ftp","unknown"}."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def safe_name(part: str) -> str:
    """Pola export._safe: segmen nama folder/file aman untuk server."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", part).strip("_") or "x"


def remote_dir(pos_code: str, username: str) -> str:
    return f"/{safe_name(pos_code)}/{safe_name(username)}"


class _EpsvFTP(ftplib.FTP):
    """ftplib.FTP dengan EPSV paksa: PASV membalas IP privat NAT (172.31.x.x)
    yang tidak bisa diraih; EPSV hanya membalas port, host = host kontrol."""

    def makepasv(self):
        resp = self.sendcmd("EPSV")  # "229 Entering Extended Passive Mode (|||port|)"
        m = re.search(r"\(\|\|\|(\d+)\|\)", resp)
        if not m:
            raise ftplib.error_proto(resp)
        return self.host, int(m.group(1))


def _classify(exc: Exception) -> FtpError:
    """530 -> auth; socket/timeout/EOF -> network; error_perm/temp lain -> ftp."""
    if isinstance(exc, FtpError):
        return exc
    if isinstance(exc, ftplib.error_perm):
        code = "auth" if str(exc).startswith("530") else "ftp"
    elif isinstance(exc, (ftplib.error_temp, ftplib.error_proto)):
        code = "ftp"
    elif isinstance(exc, (OSError, EOFError)):  # termasuk socket.timeout/TimeoutError
        code = "network"
    else:
        code = "unknown"
    return FtpError(code, str(exc))


def connect(host: str, port: int, username: str, password: str) -> ftplib.FTP:
    """Koneksi + login EPSV, timeout 15s. Gagal -> FtpError terklasifikasi."""
    ftp = _EpsvFTP()
    ftp.set_pasv(True)
    try:
        ftp.connect(host, int(port), timeout=TIMEOUT_S)
        ftp.login(username, password)
    except Exception as exc:
        try:
            ftp.close()
        except Exception:
            pass
        raise _classify(exc) from exc
    return ftp


def _mkd(ftp: ftplib.FTP, path: str) -> None:
    """MKD satu segmen; folder sudah ada -> 550 ditoleransi."""
    try:
        ftp.mkd(path)
    except ftplib.error_perm as exc:
        if not str(exc).startswith("550"):
            raise


def upload_file(ftp: ftplib.FTP, local_path: Path, rdir: str, filename: str):
    """MKD per segmen, STOR {filename}.part, verifikasi SIZE, RNFR/RNTO final.
    SIZE mismatch -> DELE part + FtpError("ftp"). Return (remote_path, size_bytes)."""
    size = local_path.stat().st_size
    part = f"{rdir}/{filename}.part"
    final = f"{rdir}/{filename}"
    try:
        cur = ""
        for seg in rdir.strip("/").split("/"):
            if not seg:
                continue
            cur += "/" + seg
            _mkd(ftp, cur)
        with open(local_path, "rb") as f:
            ftp.storbinary(f"STOR {part}", f)
        remote_size = ftp.size(part)
        if remote_size != size:
            try:
                ftp.delete(part)
            except ftplib.all_errors:
                pass
            raise FtpError("ftp", f"Ukuran tidak cocok: server {remote_size} != lokal {size}")
        try:
            ftp.rename(part, final)  # RNFR/RNTO (atomic overwrite di server POSIX)
        except ftplib.error_perm:
            # Server FTP yang menolak RNTO ke file eksisting: hapus target dulu lalu rename
            try:
                ftp.delete(final)
            except ftplib.all_errors:
                pass
            ftp.rename(part, final)
    except FtpError:
        raise
    except Exception as exc:
        raise _classify(exc) from exc
    return final, size


def test_connection(host: str, port: int, username: str, password: str) -> None:
    """Probe tulis: connect + MKD/RMD .probe-sla-ftp (cleanup). Gagal -> FtpError."""
    ftp = connect(host, port, username, password)
    try:
        _mkd(ftp, "/.probe-sla-ftp")
        ftp.rmd("/.probe-sla-ftp")
    except Exception as exc:
        raise _classify(exc) from exc
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


def _self_check() -> None:
    import argparse
    import os
    import tempfile

    p = argparse.ArgumentParser(description="Self-check FTP live (T26)")
    p.add_argument("--host", default=os.environ.get("SLA_FTP_HOST", ""))
    p.add_argument("--port", type=int, default=int(os.environ.get("SLA_FTP_PORT", "21")))
    p.add_argument("--user", default=os.environ.get("SLA_FTP_USER", ""))
    p.add_argument("--pass", dest="password", default=os.environ.get("SLA_FTP_PASS", ""))
    a = p.parse_args()
    if not a.host or not a.user:
        p.error("host dan user wajib (arg --host/--user atau env SLA_FTP_HOST/SLA_FTP_USER)")

    ftp = None
    try:
        ftp = connect(a.host, a.port, a.user, a.password)
        print(f"connect OK ({a.host}:{a.port}, user={a.user}, EPSV)")
        rdir = f"/.probe-sla/{safe_name(a.user)}"
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / "probe.xlsx"
            probe.write_bytes(b"probe sla ftp T26\n")
            remote_path, size = upload_file(ftp, probe, rdir, "probe.xlsx")
        print(f"upload OK ({remote_path})")
        print(f"SIZE cocok ({size} bytes)")
        print("rename OK (.part -> final)")
        ftp.delete(remote_path)
        ftp.rmd(rdir)
        ftp.rmd("/.probe-sla")
        print("cleanup OK (file + folder probe dihapus)")
    except FtpError as exc:
        print(f"GAGAL [{exc.code}] {exc.message}")
        raise SystemExit(1)
    finally:
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                pass


if __name__ == "__main__":
    _self_check()
