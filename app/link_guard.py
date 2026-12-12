#!/usr/bin/env python3
"""Where a notification may be sent: not to a cloud metadata service.

Every channel that posts to an address the user typed (webhook, Discord
webhook, ntfy, Gotify, Matrix, Apprise) asks `check` right before it
opens the connection. The LAN stays allowed on purpose — people run ntfy
and Gotify on their own network — so what is refused is narrow: the
cloud metadata names and addresses, and anything in 169.254.0.0/16 or
fe80::/10. A name is looked up and refused when any of its addresses is
one of those. A redirect is held to the same rule (`install`), so an
address that is fine can not forward to one that is not.

Checking right before the send, not only when the address is saved,
covers values that never went through the Web UI (the environment, a
restored backup) and names whose address changes after they were saved.

What it does not do: the address is looked up here and again by the
connection itself, so a name that answers differently each time can
still slip through between the two. A name that does not exist is not
asked again for 60 seconds; if it comes into being within that time it
is sent to unchecked. A name whose lookup failed for a temporary reason
is asked again each time. I did not pin the connection to the
looked-up address; the cost is a transport of our own for a case that
needs control of a DNS server the user pointed us at.
"""

import ipaddress
import socket
import time
import urllib.request
from urllib.parse import unquote, urlparse

#: Cloud metadata endpoints — credential theft targets.
CLOUD_METADATA_HOSTS = {
    "169.254.169.254",          # AWS, Azure, OpenStack, DigitalOcean (IPv4 link-local)
    "fd00:ec2::254",            # AWS IPv6 metadata
    "metadata.google.internal", # GCP
    "metadata.goog",            # GCP
    "metadata",                 # Some cloud providers' short hostname
}

#: How long a name that does not exist is not asked again; asking DNS
#: again for each message in a burst only adds waiting. Only "no such
#: name" is remembered. A temporary failure is not: the name may resolve
#: a moment later, and then it has to be checked.
_NEGATIVE_SECONDS = 60
_NO_SUCH_NAME = {getattr(socket, n) for n in ("EAI_NONAME", "EAI_NODATA")
                 if hasattr(socket, n)}
_unresolvable = {}


class LinkRefused(Exception):
    """The address is one a notification must not go to. Deliberately
    not an `OSError`/`URLError`: a channel treats those as a dead
    network and has the retry queue repeat the send; this is a no."""


def literal_ip(host):
    """The address `host` is written as, or None for a name.

    The dotted form, IPv6, and the other ways an IPv4 address can be
    written that the resolver reads as an address without asking DNS: a
    single number, hex, octal, a shortened dotted form (`2852039166`,
    `0xa9fea9fe`, `169.254.43518` are all 169.254.169.254 to
    getaddrinfo, measured on glibc, and in the review of S5 on the
    image's musl as well, 29.11.2026).
    `socket.inet_aton` reads the same forms."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.ip_address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def _bad_ip(ip):
    """Why an address is off limits, or None."""
    if ip.version == 6 and ip.scope_id is not None:
        # `fd00:ec2::254%1` is the same address as without the zone, but
        # str() keeps the zone and then it is not in the list.
        ip = ipaddress.ip_address(str(ip).partition("%")[0])
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if str(ip) in CLOUD_METADATA_HOSTS:
        return "Cloud metadata endpoint IP is blocked"
    if ip.is_link_local:
        return f"Link-local address ({ip}) is blocked"
    return None


def _resolve(host, port):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def reason(url, schemes=("http", "https"), resolve=True):
    """Why a notification must not go to `url`, or None.

    `schemes` is the list of allowed schemes, or None for no rule on the
    scheme (Apprise's address is not an ordinary link). `resolve=False`
    leaves the name lookup out, for the check at save time, which must
    not wait for DNS."""
    try:
        parsed = urlparse((url or "").strip())
        # urllib decodes percent escapes in the host before it connects
        # (`Request` unquotes it), so the rule reads the host the same way.
        host = unquote(parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        return f"Invalid URL ({exc})"
    if schemes is not None and parsed.scheme.lower() not in schemes:
        return (f"Only {' and '.join(s + '://' for s in schemes)} URLs are "
                f"allowed (got {parsed.scheme!r})")
    if not host:
        return "URL has no hostname"
    if host in CLOUD_METADATA_HOSTS:
        return f"Cloud metadata endpoint ({host}) is blocked"
    ip = literal_ip(host)
    if ip is not None:
        return _bad_ip(ip)
    if not resolve:
        return None
    asked = _unresolvable.get(host)
    if asked is not None and time.monotonic() - asked < _NEGATIVE_SECONDS:
        return None
    try:
        infos = _resolve(host, port or (443 if parsed.scheme.lower() == "https"
                                        else 80))
    except (OSError, UnicodeError) as exc:
        if isinstance(exc, socket.gaierror) and exc.errno in _NO_SUCH_NAME:
            _unresolvable[host] = time.monotonic()
        return None
    for info in infos:
        try:
            found = ipaddress.ip_address(info[4][0].partition("%")[0])
        except ValueError:
            continue
        why = _bad_ip(found)
        if why:
            return f"{host} resolves to a blocked address: {why}"
    return None


def check(url, schemes=("http", "https")):
    """Raise `LinkRefused` when a notification must not go to `url`."""
    why = reason(url, schemes=schemes)
    if why:
        raise LinkRefused(f"refused: {why}")


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an address `check` would let through."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = reason(newurl, schemes=None)
        if why:
            # The host, not the address: a redirect target can carry a
            # token in its query, and this goes into the log.
            host = urlparse(newurl).hostname or "?"
            raise LinkRefused(f"refused: redirect to {host}: {why}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_installed = False


def install():
    """Make `urllib.request.urlopen` hold every redirect to the rule
    above. Once per process; it is the same opener `urlopen` builds for
    itself, with the redirect handler swapped."""
    global _installed
    if _installed:
        return
    urllib.request.install_opener(
        urllib.request.build_opener(_GuardedRedirect))
    _installed = True
