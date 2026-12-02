"""HTTP helpers: official-host failover, proxy hooks, geo-block detection.

Only the caller-supplied base URLs are tried. This module never invents hosts.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, TypeVar
from urllib.parse import urljoin

import requests


GEO_STATUS_CODES = {451}

# Short retries on the same official URL for flaky TLS/network (no HTTP status).
# Do not use these for HTTP 4xx/5xx / 429 — those fall through to the next base.
OFFICIAL_TRANSPORT_ATTEMPTS = 3  # first try + 2 short retries
OFFICIAL_TRANSPORT_SLEEP_SECONDS = 0.3

_TRANSIENT_TRANSPORT_MARKERS = (
    "WRONG_VERSION_NUMBER",
    "SSLEOFError",
    "SSLError",
    "SSL:",
    "ConnectionReset",
    "Connection reset",
    "Connection aborted",
    "ConnectionError",
    "ConnectTimeout",
    "ReadTimeout",
    "Read timed out",
    "timed out",
    "Timeout",
    "Max retries exceeded",
    "Failed to establish a new connection",
    "Remote end closed connection",
)


def is_transient_transport_error(exc: BaseException) -> bool:
    """True for flaky TLS/network failures that carry no HTTP status.

    HTTP 4xx/5xx (including 429) are never treated as transient here.
    """
    status = getattr(exc, "status", None)
    if status is not None:
        return False
    if isinstance(exc, requests.Timeout):
        return True
    if isinstance(exc, requests.ConnectionError):
        return True
    text = f"{type(exc).__name__}: {exc}"
    return any(m in text for m in _TRANSIENT_TRANSPORT_MARKERS)


T = TypeVar("T")

# Adapter/batch-level: a couple of extra attempts on a failed chain or batch
# after http_util's per-URL short retries have already been applied.
TRANSIENT_BATCH_EXTRA_ATTEMPTS = 2
TRANSIENT_BATCH_SLEEP_SECONDS = 0.3


def call_with_transient_retry(
    fn: Callable[[], T],
    *,
    extra_attempts: int = TRANSIENT_BATCH_EXTRA_ATTEMPTS,
    sleep_seconds: float = TRANSIENT_BATCH_SLEEP_SECONDS,
) -> T:
    """Retry fn on transient TLS/network errors (no HTTP status).

    HTTP 4xx/5xx, including 429, are raised immediately and not retried here.
    """
    attempts = 1 + max(0, int(extra_attempts))
    last: Optional[BaseException] = None
    for i in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if not is_transient_transport_error(exc) or i >= attempts:
                raise
            time.sleep(sleep_seconds)
    assert last is not None
    raise last


class HttpError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, url: Optional[str] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.url = url
        self.body = body


class GeoRestrictedError(HttpError):
    """HTTP 451 or an official eligibility/geo restriction message."""


def looks_like_geo_block(status: Optional[int], body: str) -> bool:
    if status in GEO_STATUS_CODES:
        return True
    text = (body or "").lower()
    needles = (
        "restricted location",
        "unavailable for legal reasons",
        "eligibility",
        "geo-restricted",
        "georestricted",
        "forbidden in your region",
        "not available in your region",
        "not available in your country",
        "block access from your country",
        "configured to block access from your country",
        "cloudfront",
        "the request could not be satisfied",
    )
    # CloudFront 403 alone is not always geo; require a country/region needle unless 451.
    if status == 403 and ("country" in text or "region" in text or "cloudfront" in text):
        return True
    return any(n in text for n in needles if n not in {"cloudfront", "the request could not be satisfied"})


def proxy_dict(https_proxy: Optional[str]) -> Optional[dict[str, str]]:
    """Build a requests proxies dict. Supports http(s) and socks5/socks5h URLs.

    SOCKS requires the PySocks extra (`pip install 'requests[socks]'` / PySocks).
    Example: socks5h://127.0.0.1:1080  (DNS resolved on the proxy side).
    """
    if not https_proxy:
        return None
    return {"http": https_proxy, "https": https_proxy}


def _via_relay(
    relay_url: str,
    relay_token: Optional[str],
    method: str,
    target_url: str,
    *,
    params: Optional[dict[str, Any]],
    json_body: Any,
    headers: Optional[dict[str, str]],
    https_proxy: Optional[str],
    timeout: float,
    session: Optional[requests.Session],
) -> HttpResult:
    from .official_hosts import is_official_url

    if not is_official_url(target_url):
        raise HttpError(f"Refusing to relay non-official URL: {target_url}", url=target_url)
    sess = session or requests.Session()
    dest = relay_url.rstrip("/") + "/forward"
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if relay_token:
        hdrs["X-Relay-Token"] = relay_token
    payload = {"method": method, "url": target_url, "params": params or {}, "json": json_body, "headers": headers or {}}
    try:
        resp = sess.post(dest, json=payload, headers=hdrs, proxies=proxy_dict(https_proxy), timeout=timeout)
    except requests.RequestException as exc:
        raise HttpError(f"Relay request failed {dest}: {exc}", url=dest) from exc
    try:
        envelope = resp.json()
    except ValueError as exc:
        raise HttpError(f"Relay returned non-JSON {dest}: {exc}", status=resp.status_code, url=dest, body=(resp.text or "")[:300]) from exc
    if resp.status_code == 401:
        raise HttpError("Relay unauthorized: check DEPEG_RELAY_TOKEN / RELAY_TOKEN", status=401, url=dest)
    if resp.status_code >= 400 and not isinstance(envelope, dict):
        raise HttpError(f"Relay HTTP {resp.status_code}", status=resp.status_code, url=dest)
    if not isinstance(envelope, dict):
        raise HttpError("Relay returned unexpected payload", status=resp.status_code, url=dest)
    if envelope.get("ok") and "data" in envelope:
        return HttpResult(
            data=envelope["data"],
            url=str(envelope.get("url") or target_url),
            status=int(envelope.get("upstream_status") or 200),
            endpoint_used=f"relay:{relay_url}",
        )
    # Upstream geo / error surfaced by the relay
    up_status = envelope.get("upstream_status")
    body = str(envelope.get("body") or envelope.get("error") or "")
    if looks_like_geo_block(up_status, body):
        raise GeoRestrictedError(
            f"Geo-restricted {up_status} via relay from {target_url}",
            status=up_status,
            url=target_url,
            body=body[:500],
        )
    raise HttpError(
        f"Relay/upstream error for {target_url}: {envelope.get('error')}",
        status=up_status or resp.status_code,
        url=target_url,
        body=body[:500],
    )


@dataclass
class HttpResult:
    data: Any
    url: str
    status: int
    endpoint_used: str
    body_preview: str = ""


def _request(
    method: str,
    bases: list[str],
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    json_body: Any = None,
    headers: Optional[dict[str, str]] = None,
    https_proxy: Optional[str] = None,
    timeout: float = 20.0,
    session: Optional[requests.Session] = None,
    relay_url: Optional[str] = None,
    relay_token: Optional[str] = None,
    relay_mode: str = "fallback",
) -> HttpResult:
    if not bases:
        raise HttpError("No base URLs configured")
    sess = session or requests.Session()
    proxies = proxy_dict(https_proxy)
    last_error: Optional[Exception] = None
    path = path if path.startswith("/") else f"/{path}"
    mode = (relay_mode or "fallback").lower()
    use_relay_first = bool(relay_url) and mode == "always"
    if use_relay_first:
        last_relay_err: Optional[Exception] = None
        for base in bases:
            target = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
            try:
                return _via_relay(
                    relay_url, relay_token, method, target,
                    params=params, json_body=json_body, headers=headers,
                    https_proxy=https_proxy, timeout=timeout, session=sess,
                )
            except Exception as exc:  # noqa: BLE001
                last_relay_err = exc
                continue
        if last_relay_err:
            raise last_relay_err if isinstance(last_relay_err, HttpError) else HttpError(str(last_relay_err))
    for base in bases:
        url = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
        for attempt in range(1, OFFICIAL_TRANSPORT_ATTEMPTS + 1):
            try:
                resp = sess.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    proxies=proxies,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_error = HttpError(f"Request failed {url}: {exc}", url=url)
                if is_transient_transport_error(exc) and attempt < OFFICIAL_TRANSPORT_ATTEMPTS:
                    time.sleep(OFFICIAL_TRANSPORT_SLEEP_SECONDS)
                    continue
                break
            body = resp.text or ""
            if looks_like_geo_block(resp.status_code, body):
                last_error = GeoRestrictedError(
                    f"Geo-restricted {resp.status_code} from {url}",
                    status=resp.status_code,
                    url=url,
                    body=body[:500],
                )
                break
            if resp.status_code >= 400:
                last_error = HttpError(
                    f"HTTP {resp.status_code} from {url}: {body[:300]}",
                    status=resp.status_code,
                    url=url,
                    body=body[:500],
                )
                # HTTP errors (incl. 429/4xx/5xx): try next base, no short TLS retry.
                break
            try:
                data = resp.json()
            except ValueError as exc:
                last_error = HttpError(f"Invalid JSON from {url}: {exc}", status=resp.status_code, url=url, body=body[:300])
                break
            return HttpResult(data=data, url=str(resp.url), status=resp.status_code, endpoint_used=base, body_preview=body[:200])
    if relay_url and mode != "always":
        for base in bases:
            target = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
            try:
                return _via_relay(
                    relay_url, relay_token, method, target,
                    params=params, json_body=json_body, headers=headers,
                    https_proxy=https_proxy, timeout=timeout, session=sess,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
    if isinstance(last_error, HttpError):
        raise last_error
    raise HttpError(str(last_error) if last_error else "All endpoints failed")


def get_json(
    bases: list[str],
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    https_proxy: Optional[str] = None,
    timeout: float = 20.0,
    session: Optional[requests.Session] = None,
    relay_url: Optional[str] = None,
    relay_token: Optional[str] = None,
    relay_mode: str = "fallback",
) -> HttpResult:
    return _request(
        "GET",
        bases,
        path,
        params=params,
        headers=headers,
        https_proxy=https_proxy,
        timeout=timeout,
        session=session,
        relay_url=relay_url,
        relay_token=relay_token,
        relay_mode=relay_mode,
    )


def post_json(
    bases: list[str],
    path: str,
    *,
    json_body: Any = None,
    headers: Optional[dict[str, str]] = None,
    https_proxy: Optional[str] = None,
    timeout: float = 20.0,
    session: Optional[requests.Session] = None,
    relay_url: Optional[str] = None,
    relay_token: Optional[str] = None,
    relay_mode: str = "fallback",
) -> HttpResult:
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    return _request(
        "POST",
        bases,
        path,
        json_body=json_body,
        headers=hdrs,
        https_proxy=https_proxy,
        timeout=timeout,
        session=session,
        relay_url=relay_url,
        relay_token=relay_token,
        relay_mode=relay_mode,
    )
