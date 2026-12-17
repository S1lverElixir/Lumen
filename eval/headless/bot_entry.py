"""Entry point for a headless Lumen subprocess: real bot code, loopback fakes only."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


class _FakeProviderError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _FakeGeminiModels:
    def __init__(self, server_url: str) -> None:
        self._server_url = server_url.rstrip("/")

    def _request(self, model: str, stream: bool) -> dict:
        payload = json.dumps({"model": model, "stream": stream, "mode": "stream" if stream else "text"}).encode("utf-8")
        req = urllib.request.Request(
            self._server_url + "/gemini/request",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise _FakeProviderError("fake gemini returned a non-object response", 500)
        if str(data.get("mode") or "") == "error":
            status = data.get("status")
            raise _FakeProviderError(str(data.get("message") or "fake gemini error"), int(status) if status else None)
        return data

    @staticmethod
    def _usage(data: dict) -> SimpleNamespace | None:
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return None
        return SimpleNamespace(
            prompt_token_count=usage.get("prompt_tokens", usage.get("prompt_token_count")),
            candidates_token_count=usage.get("completion_tokens", usage.get("candidates_token_count")),
            total_token_count=usage.get("total_tokens", usage.get("total_token_count")),
        )

    async def generate_content(self, *, model: str, contents=None, config=None, **kwargs):
        data = await asyncio.to_thread(self._request, model, False)
        text = str(data.get("text") or "".join(str(p) for p in (data.get("chunks") or [])))
        return SimpleNamespace(
            text=text,
            candidates=[SimpleNamespace(finish_reason=str(data.get("finish_reason") or "STOP"))],
            usage_metadata=self._usage(data),
        )

    async def generate_content_stream(self, *, model: str, contents=None, config=None, **kwargs):
        data = await asyncio.to_thread(self._request, model, True)
        chunks = [str(p) for p in (data.get("chunks") or [])]
        delay = float(data.get("delay_sec") or 0.0)
        finish_reason = str(data.get("finish_reason") or "STOP")
        usage = self._usage(data)

        async def _pieces():
            for piece in chunks:
                if delay > 0:
                    await asyncio.sleep(delay)
                yield SimpleNamespace(
                    text=piece,
                    candidates=[SimpleNamespace(finish_reason=None)],
                    usage_metadata=None,
                )
            yield SimpleNamespace(
                text="",
                candidates=[SimpleNamespace(finish_reason=finish_reason)],
                usage_metadata=usage,
            )

        return _pieces()


class _FakeGeminiClient:
    def __init__(self, server_url: str) -> None:
        self.aio = SimpleNamespace(models=_FakeGeminiModels(server_url))


def _patch_loopback_resolver() -> None:
    from lumen import tiktok

    class _LoopbackResolver(tiktok._PublicOnlyResolver):
        async def resolve(self, host: str, port: int = 0, family: int = 0):
            if host in ("127.0.0.1", "localhost", "::1"):
                import aiohttp

                if self._inner is None:
                    self._inner = aiohttp.resolver.DefaultResolver()
                return await self._inner.resolve(host, port=port, family=family)
            return await super().resolve(host, port=port, family=family)

    tiktok._PublicOnlyResolver = _LoopbackResolver


def main() -> None:
    server_url = os.environ.get("HEADLESS_SERVER_URL", "").strip()
    if not server_url:
        raise SystemExit("HEADLESS_SERVER_URL is required")
    _patch_loopback_resolver()
    import bot

    def _fake_client(**kwargs):
        return _FakeGeminiClient(server_url)

    bot.genai.Client = _fake_client
    asyncio.run(bot.main())


if __name__ == "__main__":
    main()
