"""Entry point for a headless Lumen subprocess: real bot code, loopback fakes only."""
from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _patch_loopback_resolver() -> None:
    """Headless runs may only resolve loopback hosts through the shared HTTP session."""
    from lumen import tiktok

    class _LoopbackResolver(tiktok._PublicOnlyResolver):
        async def resolve(self, host: str, port: int = 0, family: int = 0):
            if host in ("127.0.0.1", "localhost", "::1"):
                import aiohttp

                if self._inner is None:
                    self._inner = aiohttp.resolver.DefaultResolver()
                return await self._inner.resolve(host, port=port, family=family)
            raise socket.gaierror(f"headless run refuses non-loopback host {host!r}")

    tiktok._PublicOnlyResolver = _LoopbackResolver


def _patch_headless_endpoints(server_url: str) -> None:
    """Point provider, search and image URLs at the loopback fake server."""
    from lumen import config, images, search

    config.GROQ_BASE_URL = server_url + "/groq/openai/v1"
    images.CLOUDFLARE_AI_BASE_URL = server_url + "/cloudflare/client/v4/accounts"
    images.POLLINATIONS_IMAGE_URL = server_url + "/pollinations/prompt"
    search._DDG_LITE_URL = server_url + "/search/ddg"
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


def main() -> None:
    server_url = os.environ.get("HEADLESS_SERVER_URL", "").strip()
    if not server_url:
        raise SystemExit("HEADLESS_SERVER_URL is required")
    _patch_loopback_resolver()
    import bot

    _patch_headless_endpoints(server_url)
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
