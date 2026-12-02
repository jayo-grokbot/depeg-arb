"""SMTP email notification for scan alerts.

Credentials are read from AppConfig and ``email.password_file`` at send
time. Unconfigured sends return False silently. A failed send logs a short
class/code reason only; the password and raw SMTP exception text are never logged.

This box's default DNS may map public hosts to a tun fake-ip in
``198.18.0.0/15``. HTTPS through that path works, but SMTPS does not.
When system DNS returns only those addresses, we re-resolve over HTTPS
DoH and connect to the real IPv4 address while keeping the original
hostname for TLS.
"""

from __future__ import annotations

import ipaddress
import json
import smtplib
import socket
import ssl
import time
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional
from urllib.request import Request, urlopen

from ..config import AppConfig
from ..logutil import echo

DEFAULT_RECIPIENT = "liaozhijie3@outlook.com"
DEFAULT_PORT = 465
DEFAULT_RETRY_TIMES = 3
DEFAULT_RETRY_SLEEP_SECONDS = 2.0
SMTP_TIMEOUT_SECONDS = 20.0
DOH_TIMEOUT_SECONDS = 10.0
TUN_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)
DOH_URLS = (
    "https://cloudflare-dns.com/dns-query?name={host}&type=A",
    "https://dns.google/resolve?name={host}&type=A",
)


def read_email_password(password_file: Path | None) -> str | None:
    if password_file is None or str(password_file).strip() in {"", "."}:
        return None
    try:
        text = Path(password_file).read_text(encoding="utf-8")
    except OSError:
        return None
    password = text.rstrip("\r\n")
    return password or None


def email_configured(cfg: AppConfig | None) -> bool:
    if cfg is None:
        return False
    host = str(getattr(cfg, "email_host", "") or "").strip()
    sender = str(getattr(cfg, "email_sender", "") or getattr(cfg, "email_user", "") or "").strip()
    password_file = getattr(cfg, "email_password_file", None)
    return bool(host and sender and password_file)


def _smtp_reason(exc: BaseException) -> str:
    """Short class/code only — never ``str(exc)``, which may include credentials."""
    name = type(exc).__name__
    code = getattr(exc, "smtp_code", None)
    if code is not None:
        return f"{name} {code}"
    return name


def _close_server(server: object) -> None:
    try:
        quit_fn = getattr(server, "quit", None)
        if callable(quit_fn):
            quit_fn()
            return
    except Exception:
        pass
    try:
        close_fn = getattr(server, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception:
        pass


def is_tun_fake_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in network for network in TUN_FAKE_IP_NETWORKS)


def system_ipv4(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    ips: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips


def doh_ipv4(host: str, timeout: float = DOH_TIMEOUT_SECONDS) -> list[str]:
    headers = {"Accept": "application/dns-json"}
    ips: list[str] = []
    for template in DOH_URLS:
        url = template.format(host=host)
        try:
            req = Request(url, headers=headers, method="GET")
            with urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            continue
        for ans in data.get("Answer") or []:
            if ans.get("type") != 1:
                continue
            ip = str(ans.get("data") or "").strip()
            if not ip or is_tun_fake_ip(ip) or ip in ips:
                continue
            ips.append(ip)
        if ips:
            return ips
    return ips


def smtp_connect_targets(host: str, timeout: float = DOH_TIMEOUT_SECONDS) -> list[str]:
    """IPv4 addresses to connect to, or empty to fall back to the hostname.

    If system DNS returns only tun fake-ips, re-resolve over DoH. If that
    also fails, return empty and the caller should treat it as a hard
    resolve failure rather than retrying the fake-ip.
    """
    system = system_ipv4(host)
    real = [ip for ip in system if not is_tun_fake_ip(ip)]
    if real:
        return real
    if any(is_tun_fake_ip(ip) for ip in system):
        return doh_ipv4(host, timeout=timeout)
    return []


def _open_smtp_ssl(host: str, port: int, timeout: float, connect_ip: str | None):
    """Open SMTPS. ``connect_ip`` binds the TCP target; TLS still uses ``host``."""
    SSL = smtplib.SMTP_SSL
    if not connect_ip or connect_ip == host:
        try:
            return SSL(host, port, timeout=timeout)
        except TypeError:
            return SSL(host, port)

    class BoundSMTP_SSL(SSL):
        def __init__(self, host_, port_, timeout_=None, **kwargs):
            self.connect_ip = connect_ip
            try:
                super().__init__(host_, port_, timeout=timeout_, context=ssl.create_default_context())
            except TypeError:
                super().__init__(host_, port_, timeout=timeout_)

        def _get_socket(self, host_, port_, timeout_):
            source = getattr(self, "source_address", None)
            raw = socket.create_connection((self.connect_ip, port_), timeout_, source)
            context = getattr(self, "context", None) or ssl.create_default_context()
            return context.wrap_socket(raw, server_hostname=host)

    try:
        return BoundSMTP_SSL(host, port, timeout)
    except TypeError:
        return BoundSMTP_SSL(host, port)


def send_email(
    title: str,
    content: str,
    cfg: AppConfig | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    user: str | None = None,
    sender: str | None = None,
    recipient: str | None = None,
    password_file: Path | None = None,
    retry_times: int | None = None,
    retry_sleep_seconds: float | None = None,
) -> bool:
    """Send a plain-text email. Returns True on success, False on failure.

    Connection settings come from ``cfg`` unless an explicit keyword
    overrides them. The password is always read from the password file
    at send time.
    """
    host_v = str(host if host is not None else (getattr(cfg, "email_host", "") if cfg else "") or "").strip()
    sender_v = str(
        sender
        if sender is not None
        else (getattr(cfg, "email_sender", "") if cfg else "")
        or ""
    ).strip()
    user_v = str(
        user
        if user is not None
        else (getattr(cfg, "email_user", "") if cfg else "")
        or sender_v
    ).strip() or sender_v
    pw_file = password_file if password_file is not None else (getattr(cfg, "email_password_file", None) if cfg else None)
    if port is not None:
        port_v = int(port)
    else:
        port_v = int(getattr(cfg, "email_port", DEFAULT_PORT) or DEFAULT_PORT) if cfg else DEFAULT_PORT
    if not port_v:
        port_v = DEFAULT_PORT
    recipient_v = str(
        recipient
        if recipient is not None
        else (getattr(cfg, "email_recipient", "") if cfg else "")
        or DEFAULT_RECIPIENT
    ).strip() or DEFAULT_RECIPIENT
    if retry_times is not None:
        attempts = int(retry_times)
    else:
        attempts = int(getattr(cfg, "email_retry_times", DEFAULT_RETRY_TIMES) or DEFAULT_RETRY_TIMES) if cfg else DEFAULT_RETRY_TIMES
    attempts = max(1, attempts)
    if retry_sleep_seconds is not None:
        sleep_s = float(retry_sleep_seconds)
    else:
        sleep_s = (
            float(getattr(cfg, "email_retry_sleep_seconds", DEFAULT_RETRY_SLEEP_SECONDS) or DEFAULT_RETRY_SLEEP_SECONDS)
            if cfg
            else DEFAULT_RETRY_SLEEP_SECONDS
        )
    if sleep_s < 0:
        sleep_s = 0.0

    if not host_v or not sender_v or not pw_file:
        return False

    password = read_email_password(pw_file)
    if not password:
        echo("邮件发送失败：无法读取密码")
        return False

    targets = smtp_connect_targets(host_v, timeout=DOH_TIMEOUT_SECONDS)
    if not targets:
        system = system_ipv4(host_v)
        if system and all(is_tun_fake_ip(ip) for ip in system):
            echo("邮件发送失败：无法解析主机")
            return False
        targets = [host_v]

    msg = MIMEText(content if content is not None else "", "plain", "utf-8")
    msg["Subject"] = Header(title or "", "utf-8")
    msg["From"] = sender_v
    msg["To"] = recipient_v
    payload = msg.as_string()

    last_reason = "unknown"
    for i in range(attempts):
        server = None
        target = targets[i % len(targets)]
        connect_ip = None if target == host_v else target
        try:
            # SMTP_SSL already connects; do not call connect() again.
            server = _open_smtp_ssl(host_v, port_v, SMTP_TIMEOUT_SECONDS, connect_ip)
            server.login(user_v, password)
            server.sendmail(sender_v, [recipient_v], payload)
            return True
        except Exception as exc:
            last_reason = _smtp_reason(exc)
            if i + 1 < attempts and sleep_s:
                time.sleep(sleep_s)
        finally:
            if server is not None:
                _close_server(server)

    echo(f"邮件发送失败：{last_reason}")
    return False
