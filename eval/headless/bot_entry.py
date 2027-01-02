"""Entry point for a headless Lumen subprocess: real bot code, loopback fakes only."""
from __future__ import annotations

import asyncio
import importlib
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
_AIOHTTP_GUARD_INSTALLED = False


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False
    if port is None or not 1 <= port <= 65535:
        return False
    return parsed.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def _validate_server_url(url: str) -> str:
    if not _is_loopback_url(url):
        raise SystemExit("HEADLESS_SERVER_URL must be an http(s) loopback URL")
    return url.rstrip("/")


def _install_aiohttp_loopback_guard() -> None:
    """Reject non-loopback aiohttp URLs, including IP literals that bypass resolvers."""
    global _AIOHTTP_GUARD_INSTALLED
    if _AIOHTTP_GUARD_INSTALLED:
        return
    import aiohttp

    original = aiohttp.ClientSession._request

    async def _guarded(self, method, str_or_url, *args, **kwargs):
        if not _is_loopback_url(str(str_or_url)):
            raise aiohttp.ClientConnectionError(
                f"headless run refuses non-loopback URL {str(str_or_url)!r}"
            )
        kwargs["allow_redirects"] = False
        return await original(self, method, str_or_url, *args, **kwargs)

    aiohttp.ClientSession._request = _guarded
    _AIOHTTP_GUARD_INSTALLED = True


def _disable_aiohttp_system_proxies() -> None:
    """Disable OS/env proxy discovery for aiohttp, httpx and httpx2 clients."""
    import urllib.request

    import aiohttp.helpers as aiohttp_helpers

    aiohttp_helpers.getproxies = lambda: {}
    aiohttp_helpers.proxy_bypass = lambda url: False
    urllib.request.getproxies = lambda: {}
    for module_name in ("httpx2._utils", "httpx._utils"):
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        if hasattr(module, "getproxies"):
            module.getproxies = lambda: {}


def _install_socket_loopback_guard() -> None:
    """Block direct socket DNS lookups outside loopback in the headless subprocess."""
    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname
    real_gethostbyname_ex = socket.gethostbyname_ex

    def _check_host(host: object) -> None:
        value = str(host or "").lower()
        if value not in _LOOPBACK_HOSTS:
            raise socket.gaierror(f"headless run refuses non-loopback host {host!r}")

    def _getaddrinfo(host, port, *args, **kwargs):
        _check_host(host)
        return real_getaddrinfo(host, port, *args, **kwargs)

    def _gethostbyname(host):
        _check_host(host)
        return real_gethostbyname(host)

    def _gethostbyname_ex(host):
        _check_host(host)
        return real_gethostbyname_ex(host)

    socket.getaddrinfo = _getaddrinfo
    socket.gethostbyname = _gethostbyname
    socket.gethostbyname_ex = _gethostbyname_ex


def _patch_loopback_resolver() -> None:
    """Headless runs may only resolve loopback hosts through the shared HTTP session."""
    from lumen import tiktok

    class _LoopbackResolver(tiktok._PublicOnlyResolver):
        async def resolve(self, host: str, port: int = 0, family: int = 0):
            if host in _LOOPBACK_HOSTS:
                import aiohttp

                if self._inner is None:
                    self._inner = aiohttp.resolver.DefaultResolver()
                return await self._inner.resolve(host, port=port, family=family)
            raise socket.gaierror(f"headless run refuses non-loopback host {host!r}")

    tiktok._PublicOnlyResolver = _LoopbackResolver


def _patch_headless_endpoints(server_url: str) -> None:
    """Point provider, search, image and relay URLs at the loopback fake server."""
    from lumen import config, images, read_page, search

    config.GROQ_BASE_URL = server_url + "/groq/openai/v1"
    images.CLOUDFLARE_AI_BASE_URL = server_url + "/cloudflare/client/v4/accounts"
    images.POLLINATIONS_IMAGE_URL = server_url + "/pollinations/prompt"
    search._DDG_LITE_URL = server_url + "/search/ddg"
    search._DDG_HTML_URL = server_url + "/search/ddg_html"
    search._BING_SEARCH_URL = server_url + "/search/bing"
    search._BING_NEWS_URL = server_url + "/search/bing_news"
    search._GOOGLE_NEWS_URL = server_url + "/search/google_news"
    search._WIKI_API = server_url + "/search/wiki/{lang}/api"
    search._GEOCODE_URL = server_url + "/search/geocode"
    search._WEATHER_URL = server_url + "/search/weather"
    search._COINGECKO_URL = server_url + "/search/coingecko"
    search._FX_URL = server_url + "/search/fx/{base}"
    search._YOUTUBE_SEARCH_URL = server_url + "/search/youtube"
    search._STEAM_STORE_SEARCH_URL = server_url + "/search/steam"
    search._STACKEXCHANGE_SEARCH_URL = server_url + "/search/stackexchange"
    search._WD_API_URL = server_url + "/search/wikidata/api"
    search._WD_ENTITY_URL = server_url + "/search/wikidata/entity/{qid}.json"
    # The Deno relay origin is derived from TELEGRAM_API_BASE_URL in production;
    # headless points Telegram directly at the fake server, so keep /read there.
    read_page.proxy_origin = lambda: server_url
    # The proxy auth middleware only stamps the secret on HTTPS relay URLs; the
    # loopback fake relay is HTTP, so add the same header for its /read route.
    from lumen import telegram_transport, transport_calls

    original_middlewares = transport_calls.proxy_auth_middlewares

    async def _loopback_read_auth(request, handler):
        if (request.url.scheme == "http" and request.url.host in ("127.0.0.1", "localhost")
                and request.url.path == "/read"):
            request.headers["X-Lumen-Proxy-Secret"] = config.LUMEN_PROXY_SECRET
        return await handler(request)

    def _headless_proxy_auth_middlewares(*, proxy_secret: str = "", proxy_base_urls=()):
        return (
            *original_middlewares(proxy_secret=proxy_secret, proxy_base_urls=proxy_base_urls),
            _loopback_read_auth,
        )

    transport_calls.proxy_auth_middlewares = _headless_proxy_auth_middlewares
    telegram_transport.proxy_auth_middlewares = _headless_proxy_auth_middlewares


def _require_headless_enabled() -> None:
    raw = os.environ.get("LUMEN_HEADLESS", "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        raise SystemExit("eval/headless/bot_entry.py requires LUMEN_HEADLESS=1")
    if os.environ.get("HEADLESS_RUNNER", "").strip() != "1":
        raise SystemExit("eval/headless/bot_entry.py must be started by eval/headless/runner.py")


def _set_parent_death_signal() -> None:
    """On Linux, deliver SIGTERM to the bot when the runner process dies."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        import signal as signal_module

        libc = ctypes.CDLL(None)
        libc.prctl(1, int(signal_module.SIGTERM))
    except Exception:
        pass


def _block_dotenv_loading() -> None:
    """Prevent lumen/config.py from reading a real .env in a headless subprocess."""
    import pathlib

    real_exists = pathlib.Path.exists

    def _exists(self):
        if self.name == ".env":
            return False
        return real_exists(self)

    pathlib.Path.exists = _exists


def main() -> None:
    _require_headless_enabled()
    _set_parent_death_signal()
    for key in list(os.environ):
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            os.environ.pop(key, None)
    server_url = _validate_server_url(os.environ.get("HEADLESS_SERVER_URL", "").strip())
    _block_dotenv_loading()
    _disable_aiohttp_system_proxies()
    _patch_loopback_resolver()
    _install_aiohttp_loopback_guard()
    _install_socket_loopback_guard()
    import bot

    _patch_headless_endpoints(server_url)
    bot._HEADLESS_ENDPOINTS_PATCHED = True
    real_client = bot.genai.Client

    def _client_with_loopback_base(**kwargs):
        http_options = kwargs.get("http_options")
        if http_options is not None and hasattr(http_options, "model_copy"):
            http_options = http_options.model_copy(update={"base_url": server_url})
        else:
            http_options = bot.types.HttpOptions(api_version="v1beta", base_url=server_url)
        kwargs["http_options"] = http_options
        return real_client(**kwargs)

    bot.genai.Client = _client_with_loopback_base
    asyncio.run(bot.main())


if __name__ == "__main__":
    main()
