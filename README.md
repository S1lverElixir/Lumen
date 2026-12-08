---
title: Lumen
colorFrom: yellow
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

<p align="center">
  <img src="assets/lumen-banner.svg" alt="Lumen: Intelligence. Clarity." width="480">
</p>

<p align="center">
  <a href="https://github.com/S1lverElixir/Lumen/actions/workflows/ci.yml"><img src="https://github.com/S1lverElixir/Lumen/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.13-blue.svg" alt="Python 3.13">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
</p>

A Telegram bot styled after Claude's tone and personality (direct, warm, light on hedging), running on Munito AI with Google Gemini as the automatic reserve and automatic per-message routing between them. Groq is left for one job: transcribing voice notes. Lumen also generates images, downloads TikTok videos (usually without watermarks, watermarked copy as a last resort), and reads text back as speech. It runs as a webhook service on Hugging Face Spaces (Docker).

**Stack:** Python 3.13 · aiogram · FastAPI · google-genai · Docker


## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Deploying on Hugging Face Spaces](#deploying-on-hugging-face-spaces)
- [Configuration](#configuration)
- [Proxy setup](#proxy-setup)
- [Diagnostics](#diagnostics)
- [Commands](#commands)
- [Testing](#testing)
- [Known limitations](#known-limitations)
- [Security](#security)
- [License](#license)

> The YAML block above is Hugging Face Space metadata, not a mistake: this same `README.md` doubles as the Space card. Everything below it is normal GitHub documentation.

## Features

- **Automatic model routing.** Every message goes to whichever provider actually has what it needs: plain text and images start at Munito AI (open models over one OpenAI-compatible endpoint), with Gemini as the automatic reserve; link reading, video and audio go to Gemini, since no other provider can do them — and grounded search with the provider's own citations is Gemini-only too. Voice notes are transcribed by Groq Whisper first, which is the only thing Groq is left for. Every fresh query also gets real search results for whichever model answers, and since 12.11.2026 the model writes the queries itself: the Munito head is handed a `web_search` tool, asks the web in its own words, sees the results and may refine the query, and everything collected is attached for whatever model finally answers (exact sources — encyclopaedia, crypto and FX prices, weather — dated news and the general web are queried in parallel; game entities get fan-wiki sources prioritized (fandom.com, wiki.gg, fextralife.com, wikia.com), and a searched answer ends with a short sources section of 1-3 links). How deeply a message is thought about is chosen per request the way Claude's effort works, and the same choice bounds how many searches that message may run.
- **Streaming replies** with a self-calibrating typing-speed pacer, so answers type themselves in instead of landing in a few large chunks. Telegram link previews are disabled, so links stay compact.
When a search snippet is not enough, the bot can read the page itself through a guarded relay route (public https only, text extraction, provenance from the message or the search results). A reply that is still printing can be stopped with `/stop` (the partial answer stays and «продолжи» continues it); the Stop control is always enabled in production, including during the first second of streaming.
- **Claude-style live status.** In private and group chats search, media and link requests show a sparkle timeline ("Searching the web: <the query the model wrote>", found sources, a thinking timer) and finish with a collapsed "Thought for N seconds" block; simple answers no longer keep a final activity line. Private answers are plain messages, without Telegram reply quotes.
- **Defenses against prompt injection and identity leaks.** A deterministic input filter plus output scrubbers keep the bot from revealing which model or provider actually answered.
- **TikTok downloads** (usually without watermarks; a watermarked copy is the last resort): video, slideshows (including "live" photo slides), and original sound.
- **Image generation** through Cloudflare Workers AI (FLUX.2-klein-4b), with Pollinations.ai as the fallback. Both are free tiers; every request carries a random seed and the safety filter on. The request is rewritten into a finished frame description before it leaves, so a short phrase is enough. Edits work on an attached or replied photo (two at once when the message points at both), «ещё вариант» and «сделай 3 варианта» give a series, the aspect ratio comes from plain words (16:9, «vertical format», «poster», «phone wallpaper»), and «верни предыдущий вариант» undoes to the earlier picture without spending another slot.
- **Text-to-speech** through Gemini TTS.
- `/draw` and `/tts` also work as plain phrases at the start of a message ("draw a cat," "read this out loud"), no slash required.
- **Clarifying buttons** for short taste requests without details ("посоветуй фильм" → genre buttons instead of a guess).
- **Captionless media** (a photo, video or voice note sent without text) gets a description/summary in the chat's language; with no `/lang` set, Telegram's client language is used, and unsupported codes fall back to the model's own choice.
- **Bot language** (`/lang`): system messages in 25 languages (English by default). AI answers always follow the user's own language. The Telegram profile too — bot name, the "About" one-liner and the long description — is registered from `lumen/lang.py` at startup in 24 locales (`PROFILE_LANGS`), so it is edited in code, not in BotFather.
- **Persistent state.** An optional Upstash Redis backend keeps chat history and quota counters alive across redeploys.
- **Error tracking** through an optional Sentry integration that scrubs secrets before sending anything.

## How it works

Lumen is a single FastAPI + aiogram service. Telegram delivers updates to a webhook; duplicate `update_id` deliveries are ignored. Each message gets routed through a chain of candidate models, built on the fly from the message's content: attachments, links, and a couple of lightweight heuristics for "does this need current information" and "is this a heavy request." Plain text and images start on Munito AI, with Gemini as the automatic reserve; links, YouTube and video/audio go to Gemini, the only provider with native grounded search; since 12.11.2026 the first Munito head of a text route writes the web-search queries itself through a `web_search` tool. Every fresh query still gets an external search block attached for any provider (fact APIs, dated news, general web). The first provider that answers wins, the next one is tried as a fallback if its whole chain fails. Models on a minute-level 429 cooldown and models whose daily quota is exhausted are skipped separately.

The codebase is a modular monolith. `bot.py` is the entry point and composition root; the rest is split into focused modules: `lumen/admin.py` (FastAPI app, secret gates, admin/diag/export endpoints), `lumen/message_core.py` (message-handling core), `lumen/routes.py` (LLM calls with fallback, `_run_route`), `lumen/streaming.py` (provider-agnostic streaming), `lumen/status.py` (Claude-style live status/activity bubble), `lumen/search.py` (external search: query planning, fact/news/web layers, optional keyed provider), `lumen/agent.py` (the model-driven `web_search` loop: tool schema, planning calls, source gathering, step lines), `lumen/agent_gemini.py` (the same loop on the Gemini reserve, off by default), `lumen/read_page.py` (full-page reading through the guarded relay route, provenance and text extraction), `lumen/chat_state.py` (chat state, quotas, locks), `lumen/commands.py` (commands, TTS/draw pipelines, pick buttons), `lumen/tiktok_flow.py` (TikTok send orchestration), `lumen/rich.py` (sending: guests, Rich Messages, chunking), `lumen/media_flow.py` (Telegram attachment downloads), `lumen/transport_calls.py` (sessions, proxy rotation, Telegram calls), `lumen/errors.py` (model error classification), `lumen/limits.py` (rate window, pick queue), `lumen/router_config.py` (model routing), `lumen/formatting.py` (markdown to Telegram HTML, plus Rich Messages for tables/headings/math), `lumen/security.py` (injection and leak defenses), `lumen/message_parse.py` (links, draw/tts triggers, media references), `lumen/media.py` (mime types, file-id parsing), `lumen/images.py`, `lumen/tts.py`, `lumen/memory.py`, `lumen/quotas.py`, `lumen/tiktok.py`, `lumen/telegram_transport.py`, `lumen/state_storage.py`, `lumen/typing_pace.py`, `lumen/model_speed.py`, and `lumen/lang.py` (bot language: system messages in 25 languages). `lumen/devtrace.py` writes an always-on JSONL trace (requests, answers, passive background) for prompt debugging; any chat can stop new records with `/settings`.

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for a deeper look at routing, streaming, the security layers, and the TikTok downloader.

## Deploying on Hugging Face Spaces

1. Use the normal CI path: push a branch, open a pull request, and merge the tested commit to `main`. `sync-to-hf.yml` then mirrors that exact commit to the Space. A direct push to the Space is an owner-only emergency exception and is rejected by the sync lease as a non-ancestor.
2. Set the required secrets: `BOT_TOKEN`, `GEMINI_API_KEY`, and `ADMIN_SECRET_SEED`. Production refuses to start without the seed: admin keys must not be derived from the bot token.
3. Hugging Face builds the image from `Dockerfile` and runs `python -u bot.py`.
4. On startup the bot registers its own webhook. If that fails, check the logs for `[webhook] setWebhook failed` and register it manually:
   ```bash
   curl -H "Authorization: Bearer <ADMIN_PANEL_KEY>" https://<space-host>/webhook_url
   ```
    then fill the `register_url_template` it returns (token by hand, via curl — never open a token URL in a browser).
5. `WEBHOOK_SECRET` and `ADMIN_PANEL_KEY` are derived deterministically from `ADMIN_SECRET_SEED`. Fetch them with:
   ```bash
   curl -H "Authorization: Bearer <BOT_TOKEN>" https://<space-host>/admin_keys
   ```

Hugging Face Spaces' outbound IPs are blocked by Telegram's API at the network level, so a small proxy is required. See [Proxy setup](#proxy-setup) below.

## Configuration

Locally only `BOT_TOKEN` and `GEMINI_API_KEY` are required; on the HF Space `ADMIN_SECRET_SEED` is required as well. Everything else has a sane default; the full reference (proxy addresses, timeouts, storage, rate limiting, TikTok tuning, media concurrency) lives in **[docs/ENVIRONMENT.md](docs/ENVIRONMENT.md)**.

## Proxy setup

Hugging Face Spaces' outbound IPs are blocked by Telegram's Bot API entirely, and TikWM (the TikTok API this bot uses) returns `403` to the same IPs. Both are fixed by one small pass-through proxy, deployed separately on Deno Deploy (source: `proxy/proxy.ts`):

```bash
TELEGRAM_API_BASE_URL=https://<proxy-domain>/fetch/api.telegram.org
TIKWM_API_BASE_URL=https://<proxy-domain>/fetch/www.tikwm.com
CLOUDFLARE_AI_BASE_URL=https://<proxy-domain>/fetch/api.cloudflare.com/client/v4/accounts
LUMEN_PROXY_SECRET=<random string of at least 32 characters: without it the proxy returns 503 and the bot fails at startup>
```

In groups the bot can be addressed not only by @mention but also by a wake word at the start of a message: “Lumen, …” or “Люмен, …” (list in `GROUP_WAKE_WORDS`, kill switch `GROUP_WAKE_ENABLED`). Forwards and explicit third-person talk (“lumen is a bot”, “люмен умеет…”) do not trigger; the no-comma space form is heuristic — punctuation is more reliable.

The proxy only forwards to an explicit host allowlist (`api.telegram.org`, `www.tikwm.com`, `tikwm.com`, and `api.cloudflare.com` — the latter restricted to `/client/v4/accounts/<id>/ai/...`, because the image API token rides along in `Authorization`). `api.cloudflare.com` is here for the same reason as TikWM: Hugging Face egress to it silently hangs (prod 09.11.2026). See `proxy/proxy.ts` for the implementation and `proxy/proxy_test.ts` for its tests. Since 16.11.2026 the `.github/workflows/deploy-proxy.yml` job runs on every green CI run on `main` (the older diff-only rule missed a change once, prod 09.11.2026), but the two Deno deploy steps stay disabled until the relay's ship path is migrated: the repository variable `DENO_PROXY_DEPLOY=1` enables them, and until then a run whose deploy steps are skipped never means the proxy was updated (audit 16.11.2026). Shipping a proxy change to production is the owner's manual step — see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#deploy-paths).

## Diagnostics

Except for the unauthenticated `GET /` readiness check, all endpoints below require `Authorization: Bearer <ADMIN_PANEL_KEY>` (`/admin_keys`, covered in the deploy steps above, uses `BOT_TOKEN` instead):

| Endpoint | Purpose |
|---|---|
| `GET /` | Unauthenticated in-memory readiness check (`{"status", "ready"}`); the container healthcheck uses it. |
| `GET /diag` | Checks outbound network reachability (Telegram, Gemini, Groq, Munito, TikWM, Cloudflare AI, Pollinations, etc.) from inside the container. |
| `GET /webhook_url` | Shows the computed webhook URL and a ready-to-open registration link. |
| `GET /export_state` | Dumps all chat histories and quota counters as JSON, for manual backup. |
| `GET /devtrace?n=200` | Tails the dev trace (requests, answers, passive background) as JSON, for prompt debugging. Collection is on by default; `/settings` stops new records per chat. If the quota snapshot is missing while chat state exists, trace consent is unknown and recording stays off until storage is restored. The old `DEV_TRACE` switch was removed; an explicit `DEV_TRACE=0` is ignored. |

`/logs` (a Telegram command, owner-only) sends the current `bot.log` with secrets redacted.

## Commands

`/start`, `/reset`, `/draw`, `/tts`, `/lang`, and `/settings` show up in Telegram's command menu:

| Command | Access | Purpose |
|---|---|---|
| `/start` (`/help` is the same command, kept out of the menu) | anyone | Shows a short intro and the command list. |
| `/reset` | anyone in DMs; group admins/owner in groups | Clears the chat's conversation history. |
| `/draw [description]` | anyone | Generates an image (see [Features](#features)). |
| `/tts [text]` | anyone | Reads text out loud. |
| `/lang` | menu: anyone; changing the language: group admins/owner in groups | Bot language menu (system messages; AI answers always follow your language). |
| `/settings` | menu visible to anyone; in groups only admins/owner change it | Per-chat settings. The first switch controls the diagnostic trace: on by default, turning it off stops new records and leaves already saved ones in place. Does not affect answers or chat memory (`/reset` clears that separately). |

The trace consent is stored outside the chat snapshot, so it survives pruning, a failed snapshot read and a restart; quota recovery merges it instead of replacing it. On a group upgrade it is copied before ban and busy-chat checks when Telegram delivers the migration service message. The switch controls only the diagnostic trace: chat history and backups still keep messages, and `/reset` clears chat history. In a group, an anonymous admin may be refused by Telegram's member check; a non-anonymous admin or the bot owner can change the setting.

More owner-only commands stay out of the menu on purpose, since they surface internal details that shouldn't be visible in a group chat:

| Command | Access | Purpose |
|---|---|---|
| `/stats` | bot owner, DMs only | Active chat count, process uptime, per-model quota usage. |
| `/logs` | bot owner, DMs only | Sends `bot.log` with secrets redacted. |
| `/selftest [gemini]` | bot owner, DMs only, max once a minute | Live probe of the route heads (Munito, then Gemini only with the `gemini` argument) plus the Telegram proxy and TikWM. Successful probes count against quota. |
| `/ban <ID>` / `/unban <ID>` (or as a reply) | bot owner, DMs only | Block/unblock a user by Telegram ID. Banned users are fully ignored: no answers, no group context, no limit counters. Survives restarts. |
| `/banlist` | bot owner, DMs only | Shows banned user IDs. |

The bot keeps one chronological chat memory of up to 200 messages (group background, messages addressed to it and its answers, with author and time; its own answers also record whom they answered); older messages are folded into a long-term summary, where every fact stays on the line of the person it belongs to. In a group the bot answers the person who called it and uses other people's messages only when that request leans on them. Photos are kept as Telegram references, and up to two recent photos are attached as context (four when the message itself references a photo). `/reset` (group admins/owner) clears the memory and its summary.

## Testing

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
```

Test files live in `tests/` and follow the module split. Direct module suites cover formatting, security, routing, typing pace, images, media, model speed, search, status, memory, dev trace, page reading and both agent loops; `test_bot_*.py` covers `bot.py` by domain, with shared fakes in `bot_test_helpers.py`. Eval, CI-contract, offline-isolation, state-backup and search-trigger suites protect the tooling and deployment contracts. `audit/engineering-audit.jsonl` keeps a dated snapshot of the file and test-function inventory (1,706 test functions at the 27.11.2026 audit), not a hand-maintained README list. `conftest.py` stubs required credentials and empties provider keys so a local `.env` cannot send a test to a live API.

CI (`.github/workflows/ci.yml`) runs `pyflakes` + `pytest` + `pip-audit`, the proxy checks `deno test` / `deno check` / `deno lint`, the Workers relay tests (`node --test worker/worker.test.ts`) and a Docker image build on every push and pull request, plus a weekly scheduled run; a successful push run triggers `sync-to-hf.yml`, which mirrors the commit to the Hugging Face Space (and refuses to overwrite a direct Space hotfix), and `deploy-proxy.yml`, which runs on every green CI run on `main` but only ships `proxy/` to Deno Deploy once the `DENO_PROXY_DEPLOY` variable is enabled — until then its deploy steps are skipped (see [Proxy setup](#proxy-setup)).

## Known limitations

- Chat history and quota counters survive redeploys only if Upstash is configured (see [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md)); otherwise they live on the container's ephemeral disk and reset on every rebuild.
- YouTube downloading isn't supported, because Hugging Face Spaces' outbound IPs are blocked at the TLS handshake level. Viewing and analyzing a video by link still works.
- TikTok downloading depends on the unofficial TikWM API, not an official TikTok endpoint, and needs the proxy above to work from Hugging Face Spaces at all.
- Automated tests exercise streaming against mocked clients; live SSE has been run manually through the smoke bot, but there is no controlled integration test. See the manual smoke-test checklist in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) before touching that code path.

## Security

See [SECURITY.md](SECURITY.md) for how to report a vulnerability. Secrets are scrubbed from logs and Sentry events before they leave the container; public Space logs hash long numeric chat/user IDs. The webhook verifies Telegram's secret header, caps body size, and ignores duplicate `update_id` deliveries. `ADMIN_SECRET_SEED` is mandatory in production, so admin keys are never derived from the bot token.

## License

MIT — see [LICENSE](LICENSE).
