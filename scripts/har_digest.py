"""Ringkas & redact file HAR browser menjadi digest ringkas untuk membuat plugin POS.

Pakai:
    python scripts/har_digest.py <file.har>                 # cetak JSON digest ke stdout
    python scripts/har_digest.py <file.har> --host pos.id   # filter host tertentu
    python scripts/har_digest.py <file.har> -o out.json     # simpan ke file
    python scripts/har_digest.py --self-check               # uji internal tanpa file HAR
"""
import argparse
import base64
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlsplit

NOISE_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".css", ".js", ".mjs", ".map", ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".mp3", ".webm", ".wav", ".pdf",
)
NOISE_TYPES = {"image", "font", "stylesheet", "script", "media"}
NOISE_MIME_PREFIXES = ("image/", "font/", "text/css", "audio/", "video/")
NOISE_MIMES = {"application/javascript", "text/javascript", "application/x-javascript"}

SENSITIVE_KEY_RE = re.compile(
    r"(pass|pwd|secret|token|auth|api[_-]?key|cookie|session|otp|pin|captcha|turnstile|sig|csrf|xsrf)",
    re.I,
)
GATE_PATTERNS = {
    "turnstile": re.compile(r"challenges\.cloudflare\.com|turnstile", re.I),
    "recaptcha": re.compile(r"google\.com/recaptcha|gstatic\.com/recaptcha|recaptcha\.net", re.I),
    "hcaptcha": re.compile(r"hcaptcha\.com", re.I),
}
KEEP_HEADERS = {"content-type", "accept", "authorization", "cookie", "set-cookie", "referer", "origin"}


def _mask_secret(val: Any) -> str:
    s = "" if val is None else str(val)
    if s.count(".") == 2 and len(s) > 30 and " " not in s:
        return f"<JWT len={len(s)}>"
    return f"<REDACTED len={len(s)}>"


def _redact_header(name: str, value: str) -> str:
    low = name.lower()
    if low == "authorization":
        parts = value.split(" ", 1)
        return f"{parts[0]} {_mask_secret(parts[1])}" if len(parts) == 2 else _mask_secret(value)
    if low == "cookie":
        names = [p.split("=", 1)[0].strip() for p in value.split(";") if "=" in p]
        return "; ".join(f"{n}=<REDACTED>" for n in names) or "<REDACTED>"
    if low == "set-cookie":
        parts = [p.strip() for p in value.split(";")]
        head = parts[0].split("=", 1)[0] + "=<REDACTED>" if "=" in parts[0] else "<REDACTED>"
        flags = [p for p in parts[1:] if p.lower().split("=")[0] in ("path", "domain", "httponly", "secure", "samesite")]
        return "; ".join([head] + flags)
    if SENSITIVE_KEY_RE.search(low):
        return _mask_secret(value)
    return value[:200]


def _redact_obj(obj: Any, max_items: int = 2, depth: int = 0) -> Any:
    if depth > 6:
        return "<MAX_DEPTH>"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if SENSITIVE_KEY_RE.search(str(k)) and not isinstance(v, (dict, list)):
                out[k] = _mask_secret(v)
            else:
                out[k] = _redact_obj(v, max_items=max_items, depth=depth + 1)
        return out
    if isinstance(obj, list):
        sample = [_redact_obj(x, max_items=max_items, depth=depth + 1) for x in obj[:max_items]]
        if len(obj) > max_items:
            sample.append({"__truncated_list_len__": len(obj)})
        return sample
    if isinstance(obj, str) and len(obj) > 300:
        return obj[:300] + f"...<len={len(obj)}>"
    return obj


class _HtmlDigest(HTMLParser):
    """Ekstrak bentuk form login & header/contoh tabel dari halaman HTML (SSR)."""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.forms: List[Dict[str, Any]] = []
        self.table_headers: List[str] = []
        self.table_rows: List[List[str]] = []
        self._in_title = False
        self._form: Optional[Dict[str, Any]] = None
        self._cell_tag: Optional[str] = None
        self._cell_buf: List[str] = []
        self._row: List[str] = []

    def handle_starttag(self, tag: str, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "form":
            self._form = {"action": a.get("action", ""), "method": a.get("method", "GET"), "inputs": []}
            self.forms.append(self._form)
        elif tag in ("input", "select", "button") and self._form is not None:
            info = {k: a[k] for k in ("name", "id", "type", "placeholder") if a.get(k)}
            if info:
                info["tag"] = tag
                self._form["inputs"].append(info)
        elif tag == "tr":
            self._row = []
        elif tag in ("th", "td"):
            self._cell_tag = tag
            self._cell_buf = []

    def handle_endtag(self, tag: str):
        if tag == "title":
            self._in_title = False
        elif tag == "form":
            self._form = None
        elif tag in ("th", "td") and self._cell_tag == tag:
            txt = " ".join("".join(self._cell_buf).split())[:80]
            if tag == "th" and len(self.table_headers) < 25:
                self.table_headers.append(txt)
            elif tag == "td":
                self._row.append(txt)
            self._cell_tag = None
        elif tag == "tr" and self._row and len(self.table_rows) < 2:
            self.table_rows.append(self._row[:25])
            self._row = []

    def handle_data(self, data: str):
        if self._in_title and len(self.title) < 120:
            self.title += data.strip()
        elif self._cell_tag:
            self._cell_buf.append(data)


def _decode_content(content: Dict[str, Any]) -> str:
    text = content.get("text") or ""
    if content.get("encoding") == "base64" and text:
        try:
            return base64.b64decode(text).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return text


def _parse_req_body(post: Optional[Dict[str, Any]]) -> Any:
    if not post:
        return None
    mime = (post.get("mimeType") or "").lower()
    text = post.get("text") or ""
    if "json" in mime or text.lstrip().startswith(("{", "[")):
        try:
            return _redact_obj(json.loads(text))
        except Exception:
            pass
    if post.get("params"):
        return _redact_obj({p.get("name", ""): p.get("value", "") for p in post["params"]})
    if "x-www-form-urlencoded" in mime and text:
        return _redact_obj(dict(parse_qsl(text, keep_blank_values=True)))
    return text[:300] if text else None


def _parse_res_body(content: Dict[str, Any], mime: str, max_items: int) -> Any:
    text = _decode_content(content)
    if not text:
        return None
    if "json" in mime or text.lstrip().startswith(("{", "[")):
        try:
            return _redact_obj(json.loads(text), max_items=max_items)
        except Exception:
            pass
    if "html" in mime:
        p = _HtmlDigest()
        p.feed(text[:200_000])  # shortcut: cap HTML parse size to 200KB, raise if SSR table sits lower
        out: Dict[str, Any] = {"html_title": p.title}
        if p.forms:
            out["forms"] = p.forms[:5]
        if p.table_headers or p.table_rows:
            out["table_headers"] = p.table_headers
            out["table_rows"] = p.table_rows
        return out
    return text[:400]


def _filter_headers(headers: List[Dict[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for h in headers or []:
        name = h.get("name", "")
        low = name.lower()
        if low in KEEP_HEADERS or low.startswith("x-") or SENSITIVE_KEY_RE.search(low):
            val = _redact_header(name, h.get("value", ""))
            out[name] = f"{out[name]} | {val}" if name in out else val
    return out


def _is_noise(entry: Dict[str, Any], path: str, mime: str) -> bool:
    if (entry.get("request", {}).get("method") or "").upper() == "OPTIONS":
        return True
    rtype = (entry.get("_resourceType") or "").lower()
    if rtype in NOISE_TYPES:
        return True
    if any(path.lower().endswith(ext) for ext in NOISE_EXTS):
        return True
    base_mime = mime.split(";", 1)[0].strip().lower()
    if base_mime in NOISE_MIMES or any(base_mime.startswith(p) for p in NOISE_MIME_PREFIXES):
        return True
    return False


def digest_har(har: Dict[str, Any], host_filter: Optional[str] = None, max_items: int = 2) -> Dict[str, Any]:
    raw_entries = har.get("log", {}).get("entries", [])
    gates = set()
    hosts = set()
    kept: List[Dict[str, Any]] = []

    for idx, entry in enumerate(raw_entries):
        req = entry.get("request") or {}
        res = entry.get("response") or {}
        url = req.get("url") or ""
        for gname, pat in GATE_PATTERNS.items():
            if pat.search(url):
                gates.add(gname)

        u = urlsplit(url)
        host = u.netloc
        mime = (res.get("content", {}).get("mimeType") or "").lower()
        if _is_noise(entry, u.path, mime):
            continue
        if host_filter and host_filter.lower() not in host.lower():
            continue
        hosts.add(host)

        query = _redact_obj(dict(parse_qsl(u.query, keep_blank_values=True))) if u.query else {}
        item: Dict[str, Any] = {
            "idx": idx,
            "started": entry.get("startedDateTime", ""),
            "method": (req.get("method") or "").upper(),
            "url": f"{u.scheme}://{u.netloc}{u.path}",
            "status": res.get("status", 0),
            "mime": mime.split(";", 1)[0],
        }
        if query:
            item["query"] = query
        req_h = _filter_headers(req.get("headers"))
        if req_h:
            item["req_headers"] = req_h
        req_b = _parse_req_body(req.get("postData"))
        if req_b is not None:
            item["req_body"] = req_b
        res_h = _filter_headers(res.get("headers"))
        if res_h:
            item["res_headers"] = res_h
        res_b = _parse_res_body(res.get("content") or {}, mime, max_items=max_items)
        if res_b is not None:
            item["res_body"] = res_b
        kept.append(item)

    return {
        "total_entries": len(raw_entries),
        "kept_entries": len(kept),
        "hosts": sorted(hosts),
        "gates_detected": sorted(gates),
        "entries": kept,
    }


def _self_check() -> None:
    sample_har = {
        "log": {
            "entries": [
                {
                    "startedDateTime": "2026-12-08T01:00:00Z",
                    "_resourceType": "image",
                    "request": {"method": "GET", "url": "https://pos.test/logo.png", "headers": []},
                    "response": {"status": 200, "headers": [], "content": {"mimeType": "image/png", "text": ""}},
                },
                {
                    "startedDateTime": "2026-12-08T01:00:01Z",
                    "_resourceType": "script",
                    "request": {"method": "GET", "url": "https://challenges.cloudflare.com/turnstile/v0/api.js", "headers": []},
                    "response": {"status": 200, "headers": [], "content": {"mimeType": "application/javascript", "text": ""}},
                },
                {
                    "startedDateTime": "2026-12-08T01:00:02Z",
                    "_resourceType": "document",
                    "request": {"method": "GET", "url": "https://pos.test/login", "headers": []},
                    "response": {
                        "status": 200,
                        "headers": [],
                        "content": {
                            "mimeType": "text/html",
                            "text": "<title>POS Login</title><form action='/auth' method='POST'><input name='email' type='email'><input name='password' type='password'></form>",
                        },
                    },
                },
                {
                    "startedDateTime": "2026-12-08T01:00:05Z",
                    "_resourceType": "xhr",
                    "request": {
                        "method": "POST",
                        "url": "https://pos.test/api/login",
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "postData": {"mimeType": "application/json", "text": json.dumps({"email": "u@x.com", "password": "secret123"})},
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Set-Cookie", "value": "sid=supersecret; Path=/; HttpOnly"}],
                        "content": {"mimeType": "application/json", "text": json.dumps({"access_token": "aaa.bbb.ccc123456789012345678901234567890"})},
                    },
                },
                {
                    "startedDateTime": "2026-12-08T01:00:10Z",
                    "_resourceType": "fetch",
                    "request": {
                        "method": "GET",
                        "url": "https://pos.test/api/trx?from=2026-12-01&to=2026-12-02&api_key=k999",
                        "headers": [
                            {"name": "Authorization", "value": "Bearer aaa.bbb.ccc123456789012345678901234567890"},
                            {"name": "Cookie", "value": "sid=supersecret; theme=dark"},
                            {"name": "X-Signature", "value": "1700000:abcdef123456"},
                        ],
                    },
                    "response": {
                        "status": 200,
                        "headers": [],
                        "content": {
                            "mimeType": "application/json",
                            "encoding": "base64",
                            "text": base64.b64encode(json.dumps({"rows": [{"id": 1}, {"id": 2}, {"id": 3}]}).encode()).decode(),
                        },
                    },
                },
            ]
        }
    }
    out = digest_har(sample_har)
    assert out["kept_entries"] == 3, out
    assert out["gates_detected"] == ["turnstile"], out
    dumped = json.dumps(out)
    for leaked in ("secret123", "supersecret", "ccc123456789", "k999", "abcdef123456"):
        assert leaked not in dumped, f"leaked secret: {leaked}"
    assert out["entries"][0]["res_body"]["forms"][0]["inputs"][0]["name"] == "email"
    rows = out["entries"][2]["res_body"]["rows"]
    assert len(rows) == 3 and rows[2] == {"__truncated_list_len__": 3}, rows
    print("PASS: har_digest self-check")


def main() -> int:
    ap = argparse.ArgumentParser(description="Ringkas & redact file HAR untuk pembuatan plugin POS")
    ap.add_argument("file", nargs="?", help="path file .har")
    ap.add_argument("--host", help="filter hanya host yang mengandung substring ini")
    ap.add_argument("--max-items", type=int, default=2, help="jumlah contoh elemen list JSON (default: 2)")
    ap.add_argument("-o", "--out", help="simpan hasil ke file JSON (default: stdout)")
    ap.add_argument("--self-check", action="store_true", help="jalankan uji internal tanpa file HAR")
    args = ap.parse_args()

    if args.self_check:
        _self_check()
        return 0
    if not args.file:
        ap.error("berikan path file .har atau --self-check")

    path = Path(args.file)
    har = json.loads(path.read_text(encoding="utf-8-sig"))
    result = digest_har(har, host_filter=args.host, max_items=args.max_items)
    result["source"] = path.name
    rendered = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
        print(f"Wrote {args.out} ({result['kept_entries']}/{result['total_entries']} entries)")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
