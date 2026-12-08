---
name: pos-plugin
description: Build or hotfix a POS crawler as an importable plugin file for scraping-local-auto. Use when the user asks to add/create a new POS via import, hotfix/override a builtin or imported POS via import, port a reference crawler or browser HAR file (.har) to a plugin, or make a "file py untuk import pos". Codifies the two port patterns, HAR digest, the plugin contract, and the one-command validator.
---

# POS plugin (import POS)

Project: the `scraping-local-auto` repo (your current working directory). Users add new POS or
hotfix/override existing POS (including builtins) by importing a single `.py` file (halaman
**Import POS**) — no app update. Your job: produce that file, validate it, hand it over. Do NOT
register it in `crawlers/__init__.py` (that's for builtin POS).

This skill lives in the repo (`.agents/skills/pos-plugin/`) so it travels with `git clone` to any
device — no per-device setup. Paths below are repo-relative; adapt machine-specific bits (Python,
reference repo) to the current device.

## Reference source
Pick whichever source the user provides:
1. **Reference crawler repo** — proven crawlers live in the sibling repo `scraping-efd-python` under
   `utils/<pos>_crawler.py` (e.g. `C:/Users/PC/Documents/work/scraping-efd-python/utils/` on the
   owner's machine — locate or clone it on this device). Read it to learn the **login flow** and
   **data API** (endpoint, params, response shape, pagination). Ignore its proxy/pool/Selenium/2captcha
   infra — port only the flow.
2. **Browser HAR file (`.har`)** — when the user records a login → transactions → date-filter session
   and hands over a `.har` file. **NEVER read a raw `.har` directly** (huge noise + plaintext
   passwords/tokens). Run the redacting digest first:
   ```
   python scripts/har_digest.py <file.har> [--host <pos-domain>]
   ```
   From the digest, read: `gates_detected` (Turnstile/reCAPTCHA/hCaptcha), login endpoint/auth
   mechanism (cookie vs Bearer/localStorage), branch-list endpoint, and transaction endpoint
   (date/branch/pagination params + sample response rows). Reuse the redacted sample response rows
   as fixtures in `_self_check()`. Watch for HAR blind spots: SPA login DOM selectors (if not SSR)
   and dynamic JS request signatures (e.g. custom `X-Signature` headers) — ask the user or inspect
   one short snippet if needed. Keep `.har` files untracked (`*.har` is gitignored).

## Pick the pattern (least code that fully works)
1. **Subclass a builtin** — when login is the SAME as an existing builtin POS and only part of the
   flow/endpoint differs (either a new variant like `siberposv2`, or an in-place hotfix reusing the
   builtin's `pos_code`, e.g. `majoo`). `from crawlers.<builtin> import <Builtin>Crawler`, subclass
   it, declare `pos_code = "..."` explicitly in the subclass body, and override only the changed
   method(s). Inherits login + gate + the post-login gate fix.
   Exemplar (repo root, if present): `import_siberposv2.py` (subclasses `crawlers.siberpos`,
   daily `/api/summary/sales`).
2. **Full port** — when the login flow is new/different. Copy a builtin-style crawler, convert to
   the contract below. Exemplar (repo root, if present): `import_esblitepos.py` (Angular SPA login
   + HMAC signature).

A subclass of a builtin resolves fine in the frozen exe (the builtin is in the PYZ) — verified.

## Plugin contract (enforced by app/plugins.py)
- Absolute imports only: `from crawlers.base import Crawler, CrawlContext, date_chunks, stable_trx_id`
  (NEVER `from .base`). Only stdlib + modules already bundled in the app.
- `PLUGIN_API = 1` (must equal `crawlers.base.PLUGIN_API`) and `PLUGIN_VERSION = "x.y"`.
- Exactly ONE `Crawler` subclass declaring `pos_code` explicitly in its class body (lowercase start,
  `[a-z0-9_-]`, 2–32 chars). Use a new code for a new POS/variant (e.g. `siberposv2`), or reuse an
  existing plugin/builtin code (e.g. `majoo`) to override/hotfix it in-place (existing accounts and
  schedules automatically switch to the imported script; deleting the override restores the builtin).
- Implement `login(ctx,u,p)`, `list_branches(ctx)->[(key,name)]`, `scrape_branch(ctx,key,from,to)->Iterator[list[dict]]`.
  Errors via `CrawlError(code,...)`; rows need stable `trx_id`, `trx_date`, money as exact string; keep full raw row.
- Add a `_self_check()` (fake-page/session, no network) — the validator runs it.
- File lives at repo root (e.g. `import_<pos>.py`), stays UNTRACKED (it's a deliverable, not app code).

## Validate (one command — don't hand-write proof scripts)
```
python scripts/validate_plugin.py <file.py>            # dev: contract + load + self-check
python scripts/validate_plugin.py <file.py> --frozen   # + import into the PyInstaller exe (distribution risk)
```
Use the project's Python 3.9+ (on Windows bare `python` may be 2.7 — use `py -3` or the full path,
e.g. the owner's `C:/Users/PC/.pyenv/pyenv-win/versions/3.9.13/python.exe`). Use `--frozen` before
delivering (needs `sidecar/dist/sla-sidecar/sla-sidecar.exe`; build via `python scripts/build_sidecar.py`
if absent). PASS = ready to send; FAIL = fix and re-run.

## Deliver
Tell the user: Import POS → choose the file → for a new POS, create a merchant account and run a
job; for an update/override of an existing POS, existing accounts and schedules immediately use the
new script (no restart needed, and deleting an override restores the builtin).
Note any field-name assumptions (raw_json keeps the full response as source of truth). Don't commit
the plugin file unless asked; don't rebuild the app unless asked (plugins need no rebuild).
