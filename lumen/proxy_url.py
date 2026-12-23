"""lumen/proxy_url.py - one normalization and scope-validation policy for proxy/API origins.

The proxy secret is attached by a middleware that compares a raw urlsplit scope with the
normalized request URL. A base URL that parses differently in yarl would silently miss the
secret, and credentials, queries or fragments must never travel in a base URL. Keeping one
policy here prevents the Telegram, TikWM and Cloudflare paths from drifting apart.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from yarl import URL

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_proxy_url(
    raw: str | None, *, default: str = "", allow_loopback_http: bool = False,
) -> str:
    """Normalize one base URL, or return ``default`` when it is unusable.

    A bare host gets https://; plain http is upgraded to https except loopback when
    ``allow_loopback_http`` is set (local dev/tests). Credentials, queries, fragments,
    malformed schemes, bad or zero ports and paths whose yarl-normalized form differs
    from the raw scope are rejected. Leading/trailing whitespace and trailing slashes
    are stripped as before.
    """
    url = (raw or "").strip().rstrip("/")
    if not url:
        return default
    # An empty query/fragment (".../?") parses as a falsy component but still breaks
    # f"{base}/api/?url=..." and proxy-scope matching.
    if "?" in url or "#" in url:
        return default
    if "://" in url:
        if not url.lower().startswith(("http://", "https://")):
            return default
        # A second scheme after a valid one ("http://https://host") is a torn paste:
        # urlsplit would take the second scheme as the host and requests would go to host "https".
        if "://" in url.split("://", 1)[1]:
            return default
    else:
        # A scheme-less base may carry a port ("proxy.example.com:8443"). A torn paste
        # such as "http:/host:8443", "http://" or "https//host" must not become a
        # valid-looking host, so the port check looks at the authority only.
        if "//" in url:
            return default
        authority = url.split("/", 1)[0]
        if ":" in authority and not authority.rsplit(":", 1)[1].isdigit():
            return default
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return default
    if parts.scheme == "http":
        # The proxy secret rides on this origin: plaintext to a remote host must not survive.
        if not (allow_loopback_http and (parts.hostname or "").lower() in _LOOPBACK_HOSTS):
            url = "https://" + url[len("http://"):]
            try:
                parts = urlsplit(url)
            except ValueError:
                return default
    elif parts.scheme != "https":
        return default
    try:
        hostname = parts.hostname
        port = parts.port
        username = parts.username
        password = parts.password
    except ValueError:
        return default
    if (
        not hostname or port == 0
        or (port is not None and not (1 <= port <= 65535))
        or username is not None or password is not None
        or parts.query or parts.fragment
    ):
        return default
    # A path starting with "//" (from a torn "https://https//host" paste) would be parsed
    # as an authority-like fragment and never match the middleware scope.
    if (parts.path or "").startswith("//"):
        return default
    # The middleware compares the raw urlsplit path, while aiohttp/yarl normalizes the
    # actual request URL (dot segments, percent-encoding, IDN, IPv6 zone, backslashes).
    try:
        probe = URL(f"{url}/api/?url=x")
    except (TypeError, ValueError):
        return default
    scope_path = (parts.path or "").rstrip("/")
    if (
        probe.host != hostname
        or probe.port != (port or 443)
        or not (probe.path == scope_path or probe.path.startswith(scope_path + "/"))
    ):
        return default
    return url


def scope_valid(url: str) -> bool:
    """Whether a base URL is already in the exact form the middleware accepts."""
    return bool(url) and normalize_proxy_url(url) == url
