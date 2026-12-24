# Architecture

Lumen is one Python 3.13 process: a FastAPI server that receives Telegram updates over a webhook and an aiogram client that talks back to the Bot API. It runs as a Docker image on Hugging Face Spaces. A Deno pass-through proxy and a Cloudflare Worker port live in the same repository; the relay has its own deploy contract and the Worker needs a reachable host. Chat state lives on local disk or in Upstash Redis; there is no database, external queue or scheduler service.

Deeper references: [routing and search](ROUTING_AND_SEARCH.md), [feature pipelines](PIPELINES.md), [security model](SECURITY_MODEL.md), [operations](OPERATIONS.md), [regression invariants](INVARIANTS.md), [environment reference](ENVIRONMENT.md), and the [documentation index](README.md).

## Request lifecycle

1. Telegram POSTs an update to `/webhook`, authenticated by `X-Telegram-Bot-Api-Secret-Token`. The body is capped at 512 KB, in-flight updates at 100 (updates only: album processors and typing indicators are not counted against the cap), and duplicate `update_id` deliveries are ignored so a retry cannot trigger a second answer, download or quota charge.
2. `_handle_message_core` (`lumen/message_core.py`) classifies the update: TikTok link, draw or speech trigger, reply to earlier media, plain text, or an attachment.
3. `_build_route` (`lumen/router_config.py`) turns that classification into an ordered list of `(provider, model_id)` candidates.
4. `_run_route` (`lumen/route_execution.py`) tries the candidates in order. If a whole provider chain fails, the next provider in the route is tried, except where only one provider can do the job (links, video and audio are Gemini-only).
5. The answer streams into the chat when the request qualifies, or is sent as one message otherwise. A per-chat lock (`_run_under_chat_lock`) serializes chat turns; passive group background runs with `background=True` and `/stop` stays outside the lock so it can interrupt work.

## Module map

| Path | Responsibility |
|---|---|
| `bot.py` | Composition root: app wiring, webhook, startup registration, background loops. |
| `lumen/admin.py` | FastAPI app, secret gates, admin, diagnostic and export endpoints. |
| `lumen/app_context.py` | Process-lifetime objects: aiogram bot, GenAI client, shared HTTP session, chat locks. |
| `lumen/config.py` | Tokens, owner id, derived secrets, and the `_SECRET_NAMES` redaction registry. |
| `lumen/log_context.py` | Per-chat and per-user context variables carried into log records. |
| `lumen/message_core.py` | Message-handling core: classification dispatch, quotas, lock, continuation. |
| `lumen/message_parse.py` | Links, draw and speech triggers, media references, reply markers. |
| `lumen/router_config.py` | Route building, freshness classifier, reasoning-effort selection, cooldowns. |
| `lumen/route_execution.py` | Provider calls with fallback (`_run_route`), answer post-processing. |
| `lumen/streaming.py` | Provider-agnostic SSE streaming, painter integration, stop control. |
| `lumen/typing_pace.py` | Self-calibrating display pace per provider:model pair. |
| `lumen/status.py` | Live status bubble: phases, spinner, timers. |
| `lumen/search.py` | External search: query planning, fact/news/web layers, ranking. |
| `lumen/search_terms.py` | Freshness trigger words across the 25 bot languages. |
| `lumen/agent.py` | Model-driven `web_search` loop on the primary provider. |
| `lumen/agent_gemini.py` | The same `web_search` loop on the Gemini reserve (no `read_page` or auto-read); off by default. |
| `lumen/read_page.py` | Full-page reading through the guarded relay route. |
| `lumen/images.py` | Image generation and edits, provider fallback, moderation handling. |
| `lumen/tts.py` | Text-to-speech synthesis, container sniffing, cooldowns. |
| `lumen/media.py`, `lumen/media_flow.py` | Mime types, file-id parsing, attachment downloads. |
| `lumen/tiktok.py`, `lumen/tiktok_flow.py` | TikTok metadata and download logic; Telegram send orchestration. |
| `lumen/commands.py` | Commands, `/draw`, `/tts`, pick buttons, owner diagnostics. |
| `lumen/sending.py`, `lumen/formatting.py` | Sending, Rich Messages, chunking; markdown to Telegram HTML. |
| `lumen/chat_state.py`, `lumen/state_storage.py` | Chat snapshots, index, locks, storage backends. |
| `lumen/memory.py`, `lumen/quotas.py`, `lumen/limits.py` | History and summary, quota counters, rate windows, pick queue. |
| `lumen/security.py`, `lumen/system_prompt.py` | Injection and leak defenses; the persona prompt. |
| `lumen/devtrace.py` | JSONL diagnostic trace, on by default; per-chat consent, and unknown consent fails closed (see SECURITY_MODEL). |
| `lumen/errors.py`, `lumen/model_speed.py` | Error classification; measured latency used for route ordering. |
| `lumen/telegram_transport.py`, `lumen/transport_calls.py` | Sessions, proxy rotation and health, tri-state Telegram calls. |
| `lumen/proxy_url.py` | Shared normalization and yarl scope validation for Telegram, TikWM and Cloudflare proxy/API origins. |
| `lumen/lang.py` | System messages, command texts and bot profile strings in 25 languages. |

### Naming

Module names follow the subsystem they own; two were actively misleading and were renamed:
`lumen/routes.py` read like HTTP endpoints in a FastAPI app and is now `lumen/route_execution.py`,
and `lumen/rich.py` is the one outbound text sender (chunking, guest answers, HTML fallbacks), not
only Rich Messages, so it is now `lumen/sending.py`. The re-exports and aliases (`lumen_routes`,
`lumen_rich`) keep tests and call sites stable.

Three historical catch-alls keep their names on purpose; a split is a separate multi-module
refactor with real merge risk, not a rename:
- `lumen/commands.py` (about 2.5k statements) holds commands, the draw pipeline, the TTS pipeline,
  the ban-target grammar and the settings panel. Tests patch `lumen_commands.<name>` directly.
- `lumen/chat_state.py` (about 2.2k statements) owns snapshots, the index, the replacement journal,
  the deletion queue, consent and bans; those states share locks and flags that a split would have
  to expose.
- `lumen/search.py` (about 1.6k statements) is one pipeline: query planning, sources, ranking and
  the prompt block.

Names that describe the contract but not the whole module are kept for the same reason: `devtrace`
matches the `DEV_TRACE_*` variables, `state_storage` owns the backend plus snapshot serialization,
and `limits` holds the environment parsers, rate windows and the pick queue.

## Startup: bot profile and command menu

The bot name, "About" one-liner, long description and `/` menu are registered from `lumen/lang.py` on every startup, so BotFather edits are overwritten by the next deploy and the texts stay translated and tested.

- `setMyCommands` registers the five menu commands for the default locale plus one call per locale in `COMMAND_LOCALES`.
- `_register_bot_profile` (`bot.py`) sends `setMyName`, `setMyShortDescription` and `setMyDescription` for `profile_name`, `profile_short` and `profile_description` in the default locale plus `PROFILE_LANGS` (24 locales; `fil` has no ISO 639-1 code and is skipped).
- Calls are queued one at a time with a 0.6 s gap. The startup pass sends only the first `_PROFILE_STARTUP_FIELDS`; an hourly maintenance loop drains the rest. A localized field whose text equals the default is not sent at all, and each payload is compared with the paired `getMy*` read first, so an unchanged redeploy sends nothing and a cold profile sends 49 fields.
- Field lengths follow the Bot API caps (64 / 120 / 500 characters). Registration is not on the message path: a failure is logged and startup still serves `/webhook`.

## Streaming and status

For a text route, Lumen streams by editing one message. The same mechanism serves both providers: Gemini through `generate_content_stream`, Munito through SSE on `chat/completions`. Streaming is attempted on every model in the route, not only the first, so a failed head does not cost the chat its typing effect.

Telegram allows roughly one edit per second per message, so a painter task reveals buffered text on its own timer (`STREAM_PAINT_TICK_SEC`) using the measured characters-per-second of each `provider:model` pair. Every edit in a chat — status ticker, painter, final formatting — takes one shared per-chat slot; the first slice is sent immediately; streamed frames are converted through partial-safe markdown so unclosed markers are never shown raw. A frame still in flight is superseded rather than queued.

A cut stream is continued once automatically when the shown part is long enough and the message budget allows. `/stop` and the Stop control set a per-chat flag that is checked before and after every piece; the partial answer stays on screen, is stored in history with the interruption flags, and «continue» resumes from the cut. Only the question author or `OWNER_ID` can stop an answer; the control cannot be disabled in production.

The Stop control rides the live status or placeholder bubble, so the chat has no separate control message: a persistent reply-keyboard square (`■`) in private chats, handled before the chat lock like `/stop` (the click message is deleted only after an accepted stop), and an inline square button on the same bubble in groups, where a plain text press would not reach a privacy-mode bot. The control is kept across stream retries and the search pass; the DM keyboard is cleared by a deleted `ReplyKeyboardRemove` service message in the stream finally (never from the out-of-lock press handler), the group inline markup is cleared from the newest bubble, and a non-streaming fallback clears both first.

Every request with a real early stage (search, media, link, video) first gets a Claude-style status bubble: spinner, the live phase (including the model-written search query), a checked "Searched the web" line where applicable, and a collapsed "Thought for N seconds" block for real work. Plain answers without an early stage skip it. Final answers go through `sendRichMessage` (tables, headings, math) with automatic fallback to HTML; `RICH_MESSAGES_ENABLED=0` forces legacy HTML. Link previews are disabled. The manual checks that mocked streaming cannot cover are in [OPERATIONS.md](OPERATIONS.md#manual-smoke-test).

## Persistent storage

Chat memory is one chronological log per chat (`<chat_id>.json`, or `lumen:chat:<chat_id>` in Upstash) with a `chat_index.json` index; quota counters live in `global_quota.json` (`lumen:global_quota`). Each chat has its own key so one failed write cannot take down every chat.

- A failed snapshot read blocks only that chat's writes; an unreadable index is retried at most once a minute before a write, and recovered remote ids are merged with local ones rather than replacing them.
- Startup reads fan out in a bounded thread pool (`_PARALLEL_CHAT_READS`, 8 workers); reading chats in sequence made a cold start with thousands of chats last minutes.
- The log keeps group background, messages addressed to the bot and its answers, each with author and time; the bot's entries also record whom they answered. Group summaries require every durable fact to name its `@username`.
- The cap is 200 messages. At 201 the oldest 51 go through `_summarize_text`; the last 150 stay verbatim and the summary is injected as long-term memory. A failed summary keeps messages in `memory_pending` for retry. A chat can pause memory in `/settings`: `memory_enabled=False` stops using and creating summaries, trims history without queueing it, and cancels a summary in flight through `memory_epoch`; reset clears the saved summary and queue without touching history. The pause flag lives in the chat snapshot: eviction or a lost snapshot resets it to on, like the language choice.
- Photos are stored as Telegram `file_id` references, never bytes. Up to two recent photos are attached as context, four when the message references a photo.
- Without Upstash everything is on the container's ephemeral disk and resets on redeploy. The old `chat_state.json` and `ctx` field are migration sources only.

## Error tracking

If `SENTRY_DSN` is set, the SDK receives sanitized error events only; initialization is in `bot.py`. Locals, source context, headers, bodies, cookies, query strings and breadcrumbs are not collected, free-form text becomes the exception type plus a numeric HTTP status, known secrets are scrubbed, and tracing/session telemetry/GenAI auto-capture are off. The full rule set is in [SECURITY_MODEL.md](SECURITY_MODEL.md#logging-and-error-tracking).

## Deploy topology

Two production surfaces deploy independently, both gated on a green CI run of the same commit. The Hugging Face Space mirrors `main` through `sync-to-hf.yml` with a lease check; the Deno proxy ships through `deploy-proxy.yml` only when `DENO_PROXY_DEPLOY=1`, and its manual fallback is documented. The Cloudflare Worker in `worker/` keeps the relay contract but needs a host the Space can reach. Routes, commands and gate commands are in [OPERATIONS.md](OPERATIONS.md#deploy-paths).
