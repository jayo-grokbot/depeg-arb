"""Small official-host relay the user can run on a VPS in an allowed region.

It only forwards HTTP(S) to the allow-listed official hosts in
`official_hosts.py`. It is not a general proxy and will refuse any other
destination.

Run on the VPS (Python 3.11+, no third-party deps):

    export RELAY_TOKEN=choose-a-long-secret
    python -m depeg_arb.relay --bind 0.0.0.0 --port 8787

Then on this machine set in `.env` / config:

    DEPEG_RELAY_URL=http://YOUR_VPS_IP:8787
    DEPEG_RELAY_TOKEN=choose-a-long-secret
    # or relay.mode: always   to send all venue traffic through the VPS

Protocol: POST {relay}/forward
  Header: X-Relay-Token: <token>   (required if RELAY_TOKEN is set)
  JSON: {"method":"GET"|"POST","url":"https://official-host/path","params":{},"json":null,"headers":{}}
  Response JSON: {"ok":true,"upstream_status":200,"data":...} or error.
GET {relay}/health  -> {"ok": true, "allow": [...]}
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from .official_hosts import OFFICIAL_HOSTS, is_official_url

MAX_BODY = 2_000_000


def _relay_token() -> str:
    return os.environ.get("RELAY_TOKEN") or os.environ.get("DEPEG_RELAY_TOKEN") or ""


def forward(payload: dict[str, Any], timeout: float = 25.0) -> tuple[int, dict[str, Any]]:
    url = str(payload.get("url") or "")
    if not is_official_url(url):
        host = urlparse(url).hostname or ""
        return 403, {"ok": False, "error": f"host_not_allowlisted:{host}", "allow": sorted(OFFICIAL_HOSTS)}
    method = str(payload.get("method") or "GET").upper()
    if method not in {"GET", "POST"}:
        return 400, {"ok": False, "error": f"method_not_allowed:{method}"}
    params = payload.get("params") or {}
    if params and method == "GET":
        sep = "&" if urlparse(url).query else "?"
        url = url + sep + urlencode(params, doseq=True)
    headers = {"User-Agent": "depeg-arb-official-relay/0.2", "Accept": "application/json"}
    extra = payload.get("headers") or {}
    for k, v in extra.items():
        lk = str(k).lower()
        if lk in {"host", "content-length", "connection", "x-relay-token"}:
            continue
        headers[str(k)] = str(v)
    data = None
    if method == "POST":
        body = payload.get("json")
        data = json.dumps(body if body is not None else {}).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY)
            status = getattr(resp, "status", 200)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                return 502, {"ok": False, "error": "upstream_not_json", "upstream_status": status, "body": raw[:300].decode("utf-8", "replace")}
            return 200, {"ok": True, "upstream_status": status, "data": parsed, "url": url}
    except HTTPError as exc:
        raw = exc.read(MAX_BODY) if exc.fp else b""
        preview = raw[:400].decode("utf-8", "replace")
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = None
        return 200, {
            "ok": False,
            "error": f"upstream_http_{exc.code}",
            "upstream_status": exc.code,
            "data": parsed,
            "body": preview,
            "url": url,
        }
    except URLError as exc:
        return 502, {"ok": False, "error": f"upstream_error:{exc.reason}", "url": url}


class RelayHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # quieter
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        expected = _relay_token()
        if not expected:
            return True
        got = self.headers.get("X-Relay-Token") or ""
        return got == expected

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] in {"/health", "/", "/healthz"}:
            self._send(200, {"ok": True, "allow": sorted(OFFICIAL_HOSTS)})
            return
        self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?")[0] != "/forward":
            self._send(404, {"ok": False, "error": "not_found"})
            return
        if not self._authorized():
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self._send(413, {"ok": False, "error": "body_too_large"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send(400, {"ok": False, "error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"ok": False, "error": "invalid_payload"})
            return
        code, result = forward(payload)
        self._send(code, result)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Official-host-only market-data relay for depeg-arb")
    p.add_argument("--bind", default=os.environ.get("RELAY_BIND", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("RELAY_PORT", "8787")))
    args = p.parse_args(argv)
    httpd = ThreadingHTTPServer((args.bind, args.port), RelayHandler)
    print(f"official relay listening on http://{args.bind}:{args.port}  allow={len(OFFICIAL_HOSTS)} hosts  token_set={bool(_relay_token())}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
