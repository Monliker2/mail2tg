"""SSRF guard for user-supplied IMAP/SMTP hosts.

A user configures the *host* the bot will connect to. In a multi-tenant or
mixed-network deployment that hostname can resolve to internal / reserved
ranges (cloud metadata services, RFC1918, internal LBs) — the classic SSRF
vector. This module enforces a pre-connection allowlist check.

Policy (``MAIL_HOST_ALLOWLIST`` is the only knob):

  * Allowlist unset (empty)   → allow (single-operator deployment: the user
                                owns the server, so any public host is fair
                                game). This is the default.
  * Allowlist = ``"*"``       → allow any host, even if it resolves to an
                                internal range (escape hatch, e.g. for the
                                operator's own VPN / Tailscale mesh).
  * Allowlist = list          → the host (bare hostname) OR every resolved
                                address must match at least one entry.
                                Entries may be hostnames (``mail.example.com``),
                                CIDR blocks (``10.0.0.0/8``), or bare IPs.
                                Unparseable addresses that can't match are
                                treated as a fail-closed rejection.

The check runs *before* any socket / connection is opened, so no packet to
a disallowed target is ever sent — it's DNS resolution only.
"""
from __future__ import annotations

import ipaddress
import logging
import socket

from app.config import get_settings

log = logging.getLogger(__name__)


class MailHostNotAllowed(Exception):
    """Raised when a host fails the pre-connection SSRF policy."""


def _entry_match(entry: str, host: str, ip: str | None) -> bool:
    """Does *entry* (hostname / CIDR / bare IP) match *host* or *ip*?"""
    e = entry.strip().lower()
    if not e:
        return False
    # CIDR block.
    try:
        net = ipaddress.ip_network(e, strict=False)
    except ValueError:
        net = None
    if net is not None:
        if ip is not None:
            try:
                a = ipaddress.ip_address(ip)
            except ValueError:
                return False
            return a.version == net.version and a in net
        return False
    # Bare hostname / bare IP (exact-match on host).
    host_l = host.strip().lower().split(":")[0]
    return e == host_l or e.split(":")[0] == host_l


def check_mail_host(host: str, port: int) -> None:
    """Pre-connect SSRF guard. Raises :class:`MailHostNotAllowed` on failure.

    Does a DNS *resolution* (no actual socket connection) so that internal /
    disallowed hosts are rejected before any packet leaves the box.
    """
    s = get_settings()
    raw = (s.MAIL_HOST_ALLOWLIST or "").strip()
    if raw in ("", "*"):
        # Default posture (single operator): any host that resolves is OK.
        log.info("SSRF guard: no allowlist set → allowing %s:%s", host, port)
        return

    allowlist = [x for x in raw.split(",") if x.strip()]
    if not allowlist:
        return

    if not host:
        raise MailHostNotAllowed("empty host")

    # DNS resolution only.
    try:
        infos = socket.getaddrinfo(host, port)
    except (socket.gaierror, OSError) as e:
        raise MailHostNotAllowed(f"host «{host}» не резолвится: {e}") from e

    addrs = sorted({info[4][0] for info in infos})
    if not addrs:
        raise MailHostNotAllowed(f"host «{host}» не резолвится в IP")

    # An entry allows a host if EITHER the host name matches OR every
    # resolved IP matches at least one CIDR / IP entry.
    name_ok = any(_entry_match(e, host, None) for e in allowlist)
    all_ips_ok = bool(addrs) and all(
        any(_entry_match(e, host, ip) for e in allowlist) for ip in addrs
    )
    if name_ok or all_ips_ok:
        log.info("SSRF guard: host %s accepted", host)
        return

    raise MailHostNotAllowed(
        f"хост «{host}» вне разрешённого списка ({', '.join(allowlist)})"
    )
