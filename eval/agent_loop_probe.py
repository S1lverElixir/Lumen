"""Live measurement of the agent loop: what the model asks to search for, how many steps it takes, and what it finds.

Measures not “whether the block arrived,” but the overlay's behavior in practice: the number of planning
calls, the number and wording of queries, failed sources, phase time, and tokens.
The key comes only from the environment or .env; its value is never printed.
Run:  python eval/agent_loop_probe.py
Run variables: PROBE_EFFORT (for example, high — the level is pinned, and with
it the search cap becomes two: this checks whether the model refines the query
after the first result) and LUMEN_ENV_DIR (where to find .env when running from a worktree).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# .env lives only in the shared checkout: a worktree does not receive it (gitignore), while
# imports come from the worktree containing the code under test.
ENV_FILE = Path(os.getenv("LUMEN_ENV_DIR") or ROOT) / ".env"

BASE_DEFAULT = "https://api.munito.ai/inference/v1"

# Questions whose answers must be dated: varied intents from live output,
# not a single topic. The first block is what the freshness detector catches.
QUESTIONS = [
    "кто сейчас главный тренер сборной Беларуси по футболу",
    "какая ключевая ставка ЦБ России",
    "сколько стоит билет на поезд Минск Москва",
    "когда вышла Claude Opus 5.5",
    "погода в Гомеле на завтра",
    "курс доллара к российскому рублю сегодня",
    "кто выиграл Лигу наций по футболу",
    "какая сейчас версия Blender",
    "сколько серий в новом сезоне The Bear",
    "кто возглавляет NVIDIA сейчас",
    "какой процессор лучше купить для игр в 2026",
    "последние новости Беларуси за сегодня",
]


def _env(name: str, default: str = "") -> str:
    value = (os.getenv(name, "") or "").strip()
    if value:
        return value
    env_file = ENV_FILE
    if not env_file.exists():
        return default
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip().lstrip("﻿")
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return default


def _payload_stats() -> dict:
    """How many requests and tokens were sent: counted through the _munito_request wrapper."""
    return {"requests": 0, "prompt": 0, "completion": 0, "thinking": 0, "errors": 0}


async def main() -> None:
    key = _env("MUNITO_API_KEY")
    if not key:
        print("НЕТ КЛЮЧА MUNITO_API_KEY — выхожу")
        return

    import aiohttp

    from lumen import agent as lumen_agent
    from lumen import config as lumen_config
    from lumen import errors as lumen_errors
    from lumen import route_execution as lumen_routes
    from lumen.router_config import _MUNITO_ORDER, agent_max_searches, pick_reasoning_effort

    base = _env("MUNITO_BASE_URL", BASE_DEFAULT).rstrip("/")
    lumen_config.MUNITO_API_KEY = key
    lumen_config.MUNITO_BASE_URL = base
    stats = _payload_stats()

    async def fake_request(path: str, method: str = "GET", *, json_body: dict | None = None, deadline=None):
        stats["requests"] += 1
        timeout = None if deadline is None else max(0.5, deadline - time.monotonic())
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=json_body, timeout=aiohttp.ClientTimeout(total=timeout or 60.0, connect=15.0),
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    stats["errors"] += 1
                    raise lumen_routes.MunitoAPIError(f"HTTP {resp.status}: {raw[:160]}", status_code=resp.status)
                data = json.loads(raw)
        usage = data.get("usage") or {}
        stats["prompt"] += int(usage.get("prompt_tokens") or 0)
        stats["completion"] += int(usage.get("completion_tokens") or 0)
        stats["thinking"] += int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
        return data

    async def fake_build(chat_id, user_text, model_id, *, history_meta=None, current_parts=None):
        # The same system text sent in production, but without chat state or photos:
        # the loop is measured, not history assembly.
        from lumen.memory import system_prompt_with_memory

        return [{"role": "system", "content": system_prompt_with_memory(lumen_errors.get_system_prompt(model_id), {"memory_summary": ""})},
                {"role": "user", "content": user_text}]

    lumen_routes._munito_request = fake_request
    lumen_routes._build_openai_turn_messages = fake_build

    head = _MUNITO_ORDER[0]
    print(f"голова: {head} · хост {base} · вопросов {len(QUESTIONS)}")
    rows = []
    for question in QUESTIONS:
        # PROBE_EFFORT pins the level and the search cap: at high the
        # limit is two, and the run answers whether the model refines the
        # query after seeing results (after the 12.11.2026 change).
        effort = (os.getenv("PROBE_EFFORT", "").strip()
                  or pick_reasoning_effort(question, needs_freshness=True))
        limit = agent_max_searches(effort)
        t0 = time.monotonic()
        turn = await lumen_agent.run_search_turn(
            chat_id=1, user_prompt=question, clean_prompt=question, model_id=head,
            effort=effort, max_searches=limit, status=None,
            deadline=time.monotonic() + 30.0, history_meta=None,
        )
        dt = time.monotonic() - t0
        rows.append({
            "q": question[:38], "effort": effort, "limit": limit, "sec": round(dt, 2),
            "searches": turn.searches, "queries": turn.queries, "snippets": len(turn.snippets),
            "failed": turn.failed, "preambles": turn.preambles,
        })
        print(f"  {dt:5.2f}s effort={effort:6s} поиск={turn.searches} источников={len(turn.snippets):2d} "
              f"failed={turn.failed!s:5s} запросы={turn.queries}")
        await asyncio.sleep(1.5)

    print("\n=== сводка фазы ===")
    total = sum(r["sec"] for r in rows)
    searched = sum(1 for r in rows if r["searches"])
    with_sources = sum(1 for r in rows if r["snippets"])
    multi = sum(1 for r in rows if r["searches"] > 1)
    print(f"вопросов {len(rows)} · цикл сработал на {searched} · источники есть на {with_sources} "
          f"· больше одного поиска на {multi}")
    print(f"суммарное время фазы {total:.1f}s · среднее {total / len(rows):.2f}s на вопрос")
    print(f"запросов к провайдеру {stats['requests']} · ошибок {stats['errors']} · "
          f"токены in={stats['prompt']} out={stats['completion']} thinking={stats['thinking']}")
    per_request = (stats["prompt"] + stats["completion"]) // max(1, stats["requests"])
    print(f"средний токенов на запрос: {per_request}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    asyncio.run(main())
