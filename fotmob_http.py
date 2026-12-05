#!/usr/bin/env python3
"""Shared FotMob HTTP layer for the collectors.

Since ~1 Dec 2026 every ``www.fotmob.com/api/data/...`` endpoint rejects
requests that do not carry FotMob's ``x-mas`` client token with
``401`` + ``x-mas-rejected: missing``. The token is what the fotmob.com
frontend itself sends (found in its ``_app`` JS chunk, module 91878):

    body      = {"url": <path+query>, "code": <unix time, ms>,
                 "foo": "production:<build hash>", "buildTime": "<ms>"}
    signature = MD5_HEX_UPPER(JSON.stringify(body) + <build secret>)
    x-mas     = base64(JSON.stringify({"body": body, "signature": sig}))

``foo``/``buildTime``/the secret are baked into each frontend build and
rotate when FotMob deploys. So on first use this module downloads the
homepage, locates the current ``_app`` chunk and extracts the three
values from it; the constants below (verified against the live build on
2026-12-05) are only a fallback if that extraction fails. A plain HTTP
client is all this needs — no login, cookies or browser session.

The frontend also handles ``x-mas-rejected: code-expired`` by learning
the clock offset from the response ``Date`` header; ``get_json`` does
the same, and forces one token-parameter refresh on
``build-too-old``/``bad-signature``.
"""
import base64
import hashlib
import json
import re
import threading
import time
from urllib.parse import urlsplit

import requests

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "en-GB,en;q=0.9",
}

# Fallback token parameters, extracted from the live fotmob.com build on
# 2026-12-05. Used only if the runtime extraction below fails.
_FALLBACK = {
    "foo": "production:edf0a35fc44505537e6c0141bc19582a03ffb240",
    "buildTime": "1796391363542",
    "secret": "b0373f4d0743707732472d658ccc12ff7577eca80b90710e21b9b814883c99ea",
}

_HOME_URL = "https://www.fotmob.com/"
_APP_CHUNK_RE = re.compile(
    r'src="(https://static\.fotmob\.com/_next/static/chunks/pages/_app-[^"]+\.js)"')
_FOO_RE = re.compile(r'foo:"(production:[0-9a-f]+)"')
_BUILD_RE = re.compile(r'buildTime:"(\d+)"')
_SECRET_RE = re.compile(r'stringify\(\w+\)\}([0-9a-f]{64})`')

_lock = threading.Lock()
_params = None        # dict with foo/buildTime/secret once loaded
_clock_offset_ms = 0  # learned from a code-expired response's Date header


def _extract_params():
    """Fetch the current fotmob.com build's token parameters."""
    s = requests.Session()
    s.headers.update(HEADERS)
    home = s.get(_HOME_URL, timeout=30)
    home.raise_for_status()
    m = _APP_CHUNK_RE.search(home.text)
    if not m:
        raise RuntimeError("fotmob _app chunk not found on homepage")
    chunk = s.get(m.group(1), timeout=30)
    chunk.raise_for_status()
    foo = _FOO_RE.search(chunk.text)
    build = _BUILD_RE.search(chunk.text)
    secret = _SECRET_RE.search(chunk.text)
    if not (foo and build and secret):
        raise RuntimeError("token parameters not found in _app chunk")
    return {"foo": foo.group(1), "buildTime": build.group(1),
            "secret": secret.group(1)}


def _get_params(force: bool = False):
    global _params
    with _lock:
        if _params is None or force:
            try:
                _params = _extract_params()
            except Exception:  # noqa: BLE001 - fall back to baked-in values
                if _params is None:
                    _params = dict(_FALLBACK)
        return _params


def mas_headers(url: str) -> dict:
    """Build the ``x-mas`` header for one FotMob API request URL."""
    params = _get_params()
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    body = {
        "url": path,
        "code": int(time.time() * 1000) + _clock_offset_ms,
        "foo": params["foo"],
        "buildTime": params["buildTime"],
    }
    signature = hashlib.md5(
        (json.dumps(body, separators=(",", ":")) + params["secret"]).encode()
    ).hexdigest().upper()
    payload = json.dumps({"body": body, "signature": signature},
                         separators=(",", ":"))
    return {"x-mas": base64.b64encode(payload.encode()).decode()}


def get_json(session: requests.Session, url: str, tries: int = 4):
    """GET ``url`` as JSON with the x-mas token; drop-in replacement for
    the identical helper the collectors used before (same retry/backoff
    behaviour), plus code-expired clock-skew recovery."""
    global _clock_offset_ms
    last = None
    refreshed = False
    for i in range(tries):
        try:
            r = session.get(url, headers=mas_headers(url), timeout=30)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
            if r.status_code == 401:
                reason = r.headers.get("x-mas-rejected") or ""
                if reason == "code-expired":
                    date = r.headers.get("date")
                    if date:
                        from email.utils import parsedate_to_datetime
                        try:
                            server_ms = int(
                                parsedate_to_datetime(date).timestamp() * 1000)
                            _clock_offset_ms = server_ms - int(time.time() * 1000)
                        except Exception:  # noqa: BLE001
                            pass
                elif reason in ("build-too-old", "bad-signature") and not refreshed:
                    _get_params(force=True)
                    refreshed = True
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url} failed: {last}")
