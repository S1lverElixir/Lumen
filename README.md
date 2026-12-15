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

A Telegram bot with Claude's tone and personality: direct, warm, light on hedging. It answers with Munito AI's open models and an automatic Gemini reserve, routes every message by what it actually needs, searches the web when the answer could be stale, reads pages, generates images, downloads TikTok videos, and speaks text back. It runs as a webhook service on Hugging Face Spaces.

**Stack:** Python 3.13 · aiogram · FastAPI · google-genai · Docker

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Documentation](#documentation)
- [Deploying on Hugging Face Spaces](#deploying-on-hugging-face-spaces)
- [Configuration](#configuration)
- [Proxy setup](#proxy-setup)
- [Diagnostics](#diagnostics)
- [Commands](#commands)
- [Testing](#testing)
- [Known limitations](#known-limitations)
- [Security](#security)
- [Contributing](#contributing)
- [License](#license)

> The YAML block above is Hugging Face Space metadata, not a mistake: this same `README.md` doubles as the Space card. Everything below is normal GitHub documentation.

## Features

- **Automatic model routing.** Plain text and images start on Munito AI (open models over one OpenAI-compatible endpoint) with Gemini as the reserve; links, YouTube, video and audio go to Gemini, the only provider that can read them. Voice notes are transcribed by Groq Whisper first. The first provider that answers wins, and a failed chain falls to the next one.
- **Real web search.** For questions that may need current information, the model writes its own search queries through a `web_search` tool, refines them, and sees the results. Fact APIs, dated news and the general web are queried in parallel; a searched answer ends with a short sources section of 1–3 links. When a snippet is not enough, the bot reads the page itself through a guarded relay.
- **Streaming replies.** Answers type themselves in at a self-calibrated pace instead of landing in chunks. Telegram link previews are disabled. `/stop` keeps the partial answer and «продолжи» continues it; a cut stream is continued once automatically. In private chats a persistent `■` Stop square sits under the composer while an answer runs, with no extra message in the chat; in groups the same square is an inline control, shown only to the question author when Telegram accepts ephemeral messages.
- **Claude-style live status.** Search, media and link requests show a sparkle timeline with the query the model wrote, the sources found and a thinking timer, and finish with a collapsed "Thought for N seconds" block. Private answers are plain messages without reply quotes.
- **Identity and injection defenses.** A deterministic input filter and output scrubbers keep the bot from revealing which model or provider answered; page and chat text are treated as data, not instructions.
- **Image generation.** Cloudflare Workers AI (FLUX.2-klein-4b) draws and edits, with Pollinations as the fallback. Generation and edit requests are rewritten into finished descriptions, the aspect ratio comes from plain words, «ещё вариант» gives a series, and «верни предыдущий вариант» undoes without spending a slot.
- **TikTok downloads** without watermarks where possible: video, slideshows and original sound, with music titles resolved through the iTunes Lookup API.
- **Text-to-speech** through Gemini TTS; `/draw` and `/tts` also work as plain phrases at the start of a message.
- **Clarifying buttons** for short taste requests without details («посоветуй фильм» → genre buttons instead of a guess).
- **Captionless media** receives a description or summary in the chat's language; new chats fall back to Telegram's client language until a language is chosen in `/settings`.
- **Bot language** (`/settings` → Language) switches system messages across 25 languages; AI answers always follow the user's own language. The Telegram profile (name, About line, long description) is registered from code in 24 locales.
- **Persistent state.** Optional Upstash Redis keeps chat history and quota counters alive across redeploys.
- **Error tracking** through an optional Sentry integration that scrubs secrets and user content before sending anything.

## How it works

Telegram delivers updates to `/webhook`; duplicate `update_id` deliveries are ignored. Each message is classified and turned into an ordered list of candidate models. The reply streams when the route qualifies, or is sent as one message otherwise. A per-chat lock serializes turns, so one busy answer cannot corrupt another.

The codebase is a modular monolith: `bot.py` is the composition root, and `lumen/` holds focused modules for routing, search, streaming, status, media pipelines, state, security and Telegram transport. [ARCHITECTURE.md](docs/ARCHITECTURE.md) has the lifecycle and the full module map.

## Documentation

The [documentation index](docs/README.md) routes every file. The main references:

- [Architecture](docs/ARCHITECTURE.md): request lifecycle, module map, streaming, storage, deploy topology.
- [Routing and search](docs/ROUTING_AND_SEARCH.md): providers, route matrix, reasoning effort, the search loop.
- [Feature pipelines](docs/PIPELINES.md): images, TikTok, speech, voice.
- [Security model](docs/SECURITY_MODEL.md): defenses, privacy, logging, relay.
- [Operations](docs/OPERATIONS.md): deploy, proxy, diagnostics, backup, manual smoke test.
- [Environment reference](docs/ENVIRONMENT.md): every variable and default.

## Deploying on Hugging Face Spaces

1. Push a branch, open a pull request, and merge the tested commit to `main`. `sync-to-hf.yml` mirrors that exact commit to the Space. A direct push to the Space is an owner-only emergency exception and is rejected by the sync lease as a non-ancestor.
2. Set the required secrets: `BOT_TOKEN`, `GEMINI_API_KEY` and `ADMIN_SECRET_SEED`. Production refuses to start without the seed, because admin keys must not be derived from the bot token.
3. Hugging Face builds the image from `Dockerfile` and runs `python -u bot.py`.
4. On startup the bot registers its own webhook. If that fails, check for `[webhook] setWebhook failed` in the logs and register manually:
   ```bash
   curl -H "Authorization: Bearer <ADMIN_PANEL_KEY>" https://<space-host>/webhook_url
   ```
   Fill the `register_url_template` it returns by hand, with curl — never open a token URL in a browser. After five failed attempts the process exits and the platform restarts the container; registering manually breaks the loop on the next start.
5. `WEBHOOK_SECRET` and `ADMIN_PANEL_KEY` are derived from `ADMIN_SECRET_SEED`; fetch them with `/admin_keys`, which takes `BOT_TOKEN` as its bearer.

Hugging Face Spaces' outbound IPs are blocked by Telegram's API, so a small proxy is required. See [Proxy setup](#proxy-setup) and [Operations](docs/OPERATIONS.md#deploy-paths) for the complete deploy picture.

## Configuration

Locally only `BOT_TOKEN` and `GEMINI_API_KEY` are required; on the Space `ADMIN_SECRET_SEED` is required too. Everything else has a sane default. The full reference — proxy addresses, timeouts, storage, rate limiting, media tuning and hardcoded limits — is [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md).

## Proxy setup

Hugging Face egress is blocked by the Telegram Bot API, rejected by TikWM, and stalled by `api.cloudflare.com`. One pass-through proxy on Deno Deploy (`proxy/proxy.ts`) fixes all three:

```bash
TELEGRAM_API_BASE_URL=https://<proxy-domain>/fetch/api.telegram.org
TIKWM_API_BASE_URL=https://<proxy-domain>/fetch/www.tikwm.com
CLOUDFLARE_AI_BASE_URL=https://<proxy-domain>/fetch/api.cloudflare.com/client/v4/accounts
LUMEN_PROXY_SECRET=<random string of at least 32 printable ASCII characters>
```

The proxy forwards only to an explicit allowlist: `api.telegram.org`, `www.tikwm.com`, `tikwm.com`, and `api.cloudflare.com` restricted to the Workers AI path because the image token rides in `Authorization`. It returns `401` on missing credentials, `503` without a valid server secret and a generic `502` on upstream failures, and follows no redirects. Its deploy steps in `deploy-proxy.yml` stay disabled until `DENO_PROXY_DEPLOY=1` is set; shipping a proxy change is a manual owner step. Details: [Operations](docs/OPERATIONS.md#proxy-setup).

In groups the bot can be addressed by @mention or by a wake word at the start of a message: “Lumen, …” or «Люмен, …» (`GROUP_WAKE_WORDS`, kill switch `GROUP_WAKE_ENABLED`). Forwards and third-person talk do not trigger.

## Diagnostics

Except for the unauthenticated `GET /` readiness check, all endpoints below require `Authorization: Bearer <ADMIN_PANEL_KEY>` (`/admin_keys`, covered in the deploy steps above, uses `BOT_TOKEN` instead):

| Endpoint | Purpose |
|---|---|
| `GET /` | Unauthenticated in-memory readiness check (`{"status", "ready"}`); the container healthcheck uses it. |
| `GET /diag` | Checks outbound network reachability (Telegram, Gemini, Groq, Munito, TikWM, Cloudflare AI, Pollinations, etc.) from inside the container. |
| `GET /webhook_url` | Shows the computed webhook URL and a registration URL template to fill in by hand and call with curl — never open it in a browser. |
| `GET /export_state` | Dumps all chat histories and quota counters as JSON, for manual backup. |
| `GET /devtrace?n=200` | Tails the diagnostic trace as JSON. Collection is on by default; `/settings` stops new records per chat. |

`/logs` (owner-only) sends `bot.log` with secrets redacted.

## Commands

`/start`, `/reset`, `/draw`, `/tts` and `/settings` show up in Telegram's command menu:

| Command | Access | Purpose |
|---|---|---|
| `/start` (`/help` is the same command, kept out of the menu) | anyone | Short intro and command list. Only a new private chat with no stored language and no history gets the language picker instead; picking a language there sends the intro in that language, whichever screen the tap came from. Chats that already have history are not prompted and keep their current language until it is changed in `/settings`. |
| `/reset` | anyone in DMs; group admins/owner in groups | Clears the chat's conversation history. |
| `/draw [description]` | anyone | Generates an image. |
| `/tts [text]` | anyone | Reads text out loud. |
| `/settings` | menu visible to anyone; in groups only admins/creator/owner change it | Per-chat settings: Language, Memory (pause keeps the saved summary unused; reset deletes it) and Privacy (the diagnostic trace is on by default; turning it off stops new records and leaves saved ones). AI answers always follow your language. |

`/stop` and `/help` are also absent from the menu; `/stop` works for the author of the running answer or the bot owner and is handled outside the chat lock. `/lang` is removed: typing it does nothing at all — no reply, no redirect, no model turn.

Owner-only commands stay out of the menu on purpose:

| Command | Access | Purpose |
|---|---|---|
| `/stats` | bot owner, DMs only | Active chat count, uptime, per-model quota usage, build stamp. |
| `/logs` | bot owner, DMs only | Sends `bot.log` with secrets redacted. |
| `/selftest [gemini]` | bot owner, DMs only, once a minute | Liveness probe of the route heads plus the Telegram proxy and TikWM (not a full production-config check). Probes spend provider tokens, but locally they run as service calls: they add nothing to `/stats` counters and do not clear exhaustion or cooldown marks. |
| `/ban <target> [reason]` / `/unban <target>` | bot owner, DMs and groups | Blocks or unblocks a user, by target or as a reply to their message. Banned users are fully ignored; bans survive restarts. |
| `/banlist` | bot owner, DMs only | Bans newest first: ID, `@username` or name snapshot, ban date and reason when recorded; long lists are cut whole-line with a shown/total counter. |

Sent by anyone else, these commands are silently ignored everywhere: no reply, no model turn, no chat or trace record. A forwarded copy never runs either. In a group the owner still gets a one-line localized refusal for `/logs`, `/stats`, `/selftest` and `/banlist`; non-owners stay silent.

**Ban targets.** `<target>` may be:

- a numeric ID, including `-100…` channel and group IDs;
- an `@username`, a bare username or a `t.me/<name>` link that the bot has seen in the chats it reads;
- a mention, including of a user without a username;
- a `tg://user?id=…` link;
- the author of the replied-to message. For a forward that is the original author; for a message sent on behalf of a chat (a channel post, an anonymous admin, a forward from such a chat) it is that chat.

An optional reason follows the target, and replying `/ban <reason>` bans the replied-to author. Re-banning with a new reason replaces it and keeps the original date; reasons are capped at 512 characters. In front of a reply, a number under six digits or a bare word counts as the start of the reason, not as a target: name a target there with `@username`, a link or an ID.

Known limits:

- The Bot API offers no username-to-ID lookup for people, so a plain `@username` the bot has no record of cannot be resolved; the bot answers with a hint instead of guessing.
- Resolution sees only senders recorded in loaded chats and stored ban snapshots. A single stale snapshot can therefore point at a former holder of a recycled name; several matches refuse as ambiguous, except `/unban`, which narrows to the still-banned matches.
- Downgrading to a build without ban annotations keeps the bans but loses their reasons.

The bot keeps one chronological chat memory of up to 200 messages, with older messages folded into a long-term summary where every fact stays attached to its author. Photos are kept as Telegram references. `/reset` clears the memory and its summary.

## Testing

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

CI runs the same suite under branch coverage and fails below 88% total. Reproduce it with `coverage run --branch --source=lumen,bot -m pytest -q` and `coverage report --sort=cover --fail-under=88`; the current baseline is 89% (statements 91%, branches 85%).

Test files in `tests/` follow the module split: direct module suites plus `test_bot_*` suites by domain, with shared fakes in `bot_test_helpers.py`. Eval, CI-contract, offline-isolation, state-backup and search-trigger suites protect the tooling and deployment contracts. `conftest.py` stubs required credentials and empties provider keys, so a local `.env` cannot send a test to a live API.

CI (`.github/workflows/ci.yml`) runs `pyflakes`, `pytest` and `pip-audit`, the Deno proxy tests and checks, the Worker tests, and a Docker image build on every push and pull request, plus a weekly scheduled run. A green push run on `main` triggers `sync-to-hf.yml` (which refuses to overwrite a direct Space hotfix) and `deploy-proxy.yml` (which ships `proxy/` only when `DENO_PROXY_DEPLOY=1`).

## Known limitations

- Chat history and quota counters survive redeploys only with Upstash configured; otherwise they live on the container's ephemeral disk.
- YouTube downloading is not supported because Hugging Face egress is blocked at the TLS handshake level. Analyzing a video by link still works.
- TikTok downloading depends on the unofficial TikWM API and needs the proxy to work from Hugging Face Spaces.
- Streaming is tested against mocked clients; live SSE is checked by hand through the smoke bot. Use the [manual smoke test](docs/OPERATIONS.md#manual-smoke-test) before touching that code path.

## Security

See [SECURITY.md](SECURITY.md) for vulnerability reporting. Secrets are scrubbed from logs and Sentry events before they leave the container; public Space logs hash long numeric ids. The webhook verifies Telegram's secret header, caps the body size and ignores duplicate updates. `ADMIN_SECRET_SEED` is mandatory in production. The full defense model is [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).

## Contributing

Lumen is a personal project: there is no outside contribution process, and issues or pull requests may be declined. If you want to send a fix, read [CONTRIBUTING.md](CONTRIBUTING.md) for the local setup, the gates and the pull-request flow. AI coding agents start at [AGENTS.md](AGENTS.md).

## License

MIT — see [LICENSE](LICENSE).
