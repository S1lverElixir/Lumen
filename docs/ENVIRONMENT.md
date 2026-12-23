# Environment variables

`BOT_TOKEN` and `GEMINI_API_KEY` are required. On the Hugging Face Space `ADMIN_SECRET_SEED` is required too: without it the bot refuses to start, because admin keys must not be derived from the bot token. Deployments using the authenticated proxy also require `LUMEN_PROXY_SECRET` on both the bot and every proxy instance.

Naming convention (frozen for existing names — renaming a live variable needs a
simultaneous code + platform change, so existing names stay even when imperfect):
new variables are `<SUBSYSTEM>_<THING>` (`TELEGRAM_*`, `TIKWM_*`, `UPSTASH_*`,
`STREAM_*`, `ROUTE_*`). Secrets hold only tokens/keys/passwords; plain numbers,
URLs and hostnames are Variables.

On/off switches share one grammar (`lumen.limits._env_switch`): `1`/`true`/`yes`/`on`
enable, `0`/`false`/`no`/`off` disable, and an empty or unrecognized value keeps the
documented default.

## Required

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token from @BotFather. `TELEGRAM_TOKEN` and `TELEGRAM_BOT_TOKEN` are also accepted; the first non-empty one wins. |
| `GEMINI_API_KEY` | Google Gemini API key. |

## Telegram & TikWM proxy

Hugging Face Spaces' outbound IPs are blocked by Telegram's API and rejected (`403`) by TikWM. See [Proxy setup](../README.md#proxy-setup) in the main README.

| Variable | Default | Purpose |
|---|---|---|
| `LUMEN_PROXY_SECRET` | — | Required on every Deno proxy and the bot when using proxies. Use the same independently generated secret for primary and fallback instances: at least 32 printable ASCII characters without spaces (random bytes encoded as hex are recommended). Sent only in `X-Lumen-Proxy-Secret`, never in URLs or `Authorization`. |
| `TELEGRAM_API_BASE_URL` | `https://api.telegram.org` | Base URL for the Telegram Bot API. In production this points at the proxy. A bare host gets `https://`, and a plain `http://` origin is upgraded to `https://` unless the host is loopback (`127.0.0.1`, `localhost`, `::1`): the proxy secret travels on this origin, so plaintext to a remote relay is not allowed. Loopback http survives normalization, but the proxy-auth middleware rejects a non-https proxy base, so a local relay still needs https. Credentials, query, fragment, a malformed scheme or an invalid port are rejected and fall back to the direct API with a host-only warning. The same normalization and scope check applies to the fallbacks below and to the other proxy origins (TikWM and Cloudflare). |
| `TELEGRAM_API_BASE_URL_FALLBACKS` | — | Comma-separated backup proxy addresses. On a circuit-breaker trip the bot rotates through these before pausing. |
| `TELEGRAM_API_SMALL_BODY_HOSTS` | — | Comma-separated proxy hostnames deprioritised when choosing the aiogram media-relay head (startup probe and watchdog): a listed host is used only when no healthy non-small relay exists. Leave empty to use the normal large-body relay selection. |
| `TELEGRAM_PROXY_COOLDOWN_SEC` | `20` | Pause (seconds) after the circuit breaker trips, i.e. the proxy is judged unavailable. Renamed from `TG_PROXY_COOLDOWN_SEC` (Sept 2026) for a single `TELEGRAM_*` prefix — update the platform entry too, the old name is no longer read. |
| `TELEGRAM_PROXY_TRIP_THRESHOLD` | `3` | Consecutive failures (no successes in between) needed to trip the breaker. Renamed from `TG_PROXY_TRIP_THRESHOLD` (Sept 2026), same as above. |
| `TIKWM_API_BASE_URL` | — (direct requests) | Base URL for a TikWM proxy. Empty means the bot talks to both `tikwm.com` mirrors directly. A bare host gets `https://` and a plain `http://` origin is upgraded; a base path is kept (the relay routes under it). Credentials, a query, a fragment, another scheme or an invalid port are rejected at startup with a warning instead of breaking the shared HTTP session. |
| `TIKWM_API_BASE_URL_FALLBACKS` | — | Comma-separated backup TikWM proxies, tried in order if the primary one fails. Normalized like the primary; invalid entries are dropped. If the primary is configured but invalid, the first valid fallback is used rather than silently switching to direct mode. |

The proxy denies requests before forwarding: missing/wrong credentials return `401`; an unset, empty or invalid server secret returns `503`. Secrets must be printable ASCII without spaces. The header is removed before upstream requests; Telegram bot-token paths and upstream `Authorization` are unchanged. Redirects are rejected to keep requests within the host allowlist. Upstream failures return a generic `502` without exception details. Local serving requires permission to read `LUMEN_PROXY_SECRET` (`--allow-env=LUMEN_PROXY_SECRET`) as well as network permission; isolated tests require neither.

The bot applies proxy authentication to aiogram, raw Telegram/file requests and TikWM metadata requests, including configured fallbacks. The middleware limits credentials to trusted HTTPS proxy origins and base-path boundaries, never direct Telegram/TikWM or media/CDN hosts. Do not put the secret in shared session headers or the TikTok media headers.

Before publishing, configure the same `LUMEN_PROXY_SECRET` on HF and every Deno proxy. Deploy the updated bot client first, then the protected proxy: old clients cannot use the protected proxy. The updated bot refuses configured proxies without a valid secret. Proxy deployment is separate from the HF auto-deploy. The secret is included in log and Sentry redaction.

## Admin access & secrets

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_SECRET_SEED` | required on HF Spaces; local dev falls back to `BOT_TOKEN`, then to a random value | Salt used to derive `WEBHOOK_SECRET`/`ADMIN_PANEL_KEY`. Set it independently to rotate those two secrets without touching the bot's actual Telegram token. In production (HF Space) an unset seed aborts startup. |
| `OWNER_ID` / `BOT_OWNER_ID` / `ADMIN_ID` / `TELEGRAM_OWNER_ID` | — | Telegram user ID that unlocks `/logs` and `/stats` and identifies the bot owner for owner-only commands, privileged `/settings` and `/reset`, stop authorization and quota exemptions. The first non-empty *numeric* value wins; a non-numeric value is logged and ignored, and the next alias is tried. |
| `BOT_USERNAME` | `LumenAI_bot` | Fallback username; the bot fetches its real one via `getMe` on startup and uses that instead. |

## Models & providers

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | — | Groq API key. Since 05.11.2026 it is used for one thing only: Whisper transcription of voice notes and audio attachments (`whisper-large-v3-turbo`), which is far cheaper than spending Gemini quota on audio. Without it voice notes go straight to Gemini audio. |
| `MUNITO_API_KEY` | — | Munito AI key. Since 05.11.2026 Munito is the head of every plain-text and image route, with Gemini as reserve; no key means the provider stays invisible to the router and the whole route falls back to the Gemini chains. |
| `MUNITO_ENABLED` | on | Off-switch, not an on-switch: Munito is used while `MUNITO_API_KEY` is set and this value is not `0`/`false`/`off` (plus restart). Emptying the key on the Space has the same effect without a code change. History summarization does not depend on it: `_summarize_text` tries Gemini Flash-Lite first and Munito only as a fallback, so switching Munito off does not turn summaries into a plain cut. |
| `MUNITO_BASE_URL` | `https://api.munito.ai/inference/v1` | OpenAI-compatible endpoint. `api.eu.munito.ai` / `api.us.munito.ai` pin the region — note the US host serves only Qwen and OCR, no DeepSeek or GLM (checked live 05.11.2026). |
| `MUNITO_DAILY_LIMIT` | `250` | Request budget for the `/stats` Munito section and, since the 16.11.2026 audit, an enforced ceiling: the 3M tokens/day free quota (the owner's plan figure; the provider publishes no number) divided by ~11K tokens per Lumen request. Past it `_munito_route` returns nothing and the same route is served by the unconditional Gemini reserve instead of a 429 storm; the counter sums successful answers per model, so it undercounts planning calls and failures and is a storm guard, not billing. |
| `MUNITO_REASONING_EFFORT` | unset (auto) | `reasoning_effort` for Munito requests. Since 12.11.2026 the level is chosen per message by `pick_reasoning_effort` (Claude-style effort), so this variable is now a **pin**: non-empty it wins over auto-selection, empty string drops the field entirely, unset means auto. Accepted values `minimal`,`low`,`medium`,`high`,`xhigh`; the provider does not validate them (`none` answers 200 and silently changes nothing, measured 12.11.2026), while `gemma-4-12b` and `pplx-decider-v1.2` answer `400` on the parameter itself — hence the per-model capability map `_MUNITO_CAPS`. Measured at production prompt size, `medium` costs the answering call 4.0-6.0 s (median 4.0 s, mean 5.4 s) and ~5.5K tokens (reproducible: `eval/persona_models.py`, run of 12.11.2026); the 1330-1743 reasoning-token split is a one-off probe of the same day, not reproducible from the repo. The capability half of the claim IS reproducible: `python eval/provider_caps_probe.py` (10 live calls, results recorded in `eval/RESULTS.md` on 12.11.2026). |
| `EFFORT_AUTO` | on | `0`/`false`/`off` (plus restart) returns the pre-12.11.2026 scheme: flat `MUNITO_REASONING_EFFORT` for Munito, the non-heavy heuristic for Gemini `thinking_config`, and no agent search loop (its search cap is derived from the effort, so with auto off there is nothing to derive it from). |
| `AGENT_TURN_ENABLED` | on | `0`/`false`/`off` (plus restart) switches the model-driven `web_search` loop off and leaves the previous single external search over the user's own wording. Off-switch, not an on-switch. |
| `AGENT_MAX_SEARCHES` | from effort | Hard cap on external searches per message, overriding the effort table (`medium` 2, `high` 3, `xhigh` 3 since the 16.11.2026 parity audit — Claude's simple-fact guidance is 1–3 searches). `0` disables the loop by number without a code change. `_MAX_STEPS` = 3 caps *planning calls*, not searches — several `tool_calls` inside one step each count — so values above 3 can still be spent. |
| `GEMINI_DAILY_LIMITS` | — | Per-model Gemini daily limits for `/stats` as `model=limit` pairs (`gemini-2.5-flash=1500`). Models missing here show usage without a limit. |
| `CLOUDFLARE_ACCOUNT_ID` | — | Cloudflare account id for `/draw` (Workers AI). Together with the token below it makes Cloudflare the primary image provider; without either, `/draw` runs on Pollinations alone. Free plan, no card: 10,000 Neurons a day, which is ~96 FLUX.2-klein images at 1024x1024 (measured against the published rates 10.11.2026). |
| `CLOUDFLARE_API_TOKEN` | — | Workers AI API token, sent as `Authorization: Bearer`. Listed among the redacted secrets, so it never reaches `bot.log`, `/logs` or Sentry. |
| `CLOUDFLARE_IMAGE_MODEL` | `@cf/black-forest-labs/flux-2-klein-4b` | Workers AI model id for generation. FLUX.2-klein draws and edits in one model, takes Russian prompts verbatim and accepts a 1024x1024 reference as is; one 1024x1024 image costs 104.2 Neurons (~96 a day). |
| `CLOUDFLARE_EDIT_MODEL` | same as `CLOUDFLARE_IMAGE_MODEL` | Workers AI model id for `/draw`-style edits driven by reference images (`input_image_0`, plus `input_image_1` when the request names two, measured 10.11.2026). Pollinations has no edit mode, so an edit never falls back to it. |
| `CLOUDFLARE_AI_BASE_URL` | `https://api.cloudflare.com/client/v4/accounts` | Workers AI base. `api.cloudflare.com` silently drops connections from Hugging Face egress (prod 09.11.2026: every `/draw` hung to the attempt timeout), so on the Space this must point at the relay instead: `https://<proxy-domain>/fetch/api.cloudflare.com/client/v4/accounts`. Bare-host and plain `http://` spellings are normalized to `https://` once and the same value is used for the image requests and the proxy-secret scope; direct `api.cloudflare.com` never receives the secret. The relay only opens the `/client/v4/accounts/<id>/ai/...` path, and a change to that host list has to reach Deno: The proxy workflow runs on every green CI run on `main`, but actual deployment still requires `DENO_PROXY_DEPLOY=1` and successful deploy steps (see [OPERATIONS.md](OPERATIONS.md#deploy-paths), "Deploy paths"). |
| `POLLINATIONS_IMAGE_MODEL` | `sana` | Reserve provider model. Measured 09.11.2026 the free endpoint ignores this parameter entirely and always serves `sana` (`GET /models` returns `["sana"]`); the value is still sent so a future catalog change is visible in `/diag`. The old five-model catalog and the prompt-based style picker were deleted the same day: they selected nothing. sana mangles Cyrillic to `?` while the URL is parsed, so a prompt that is still non-ASCII when it reaches this provider is refused instead of drawing unrelated junk (review 10.11.2026). |
| `IMAGE_APP_REFERRER` | `lumen-telegram-bot` | Sent as `referrer` to Pollinations, which logs the calling app name for keyless traffic. |
| `VOICE_TRANSCRIBE_MAX_BYTES` | `10485760` (10 MB) | Voice/audio attachments larger than this skip Whisper transcription and go straight to Gemini audio, as before. |
| `GROUP_WAKE_ENABLED` | `1` | Adds word-based invocation in groups: a message starting with a wake word («Люмен, …», «Lumen, …») is treated like a mention. Set `0` to require @mention only. Forwards are ignored, third-person mentions do not trigger. |
| `GROUP_WAKE_WORDS` | `люмен,lumen` | Comma-separated wake words for groups (case-insensitive, start of message only, delimiter required). |
| `PROMPT_REQUEST_LAST` | `1` | One turn prompt layout: with `1` the participant list, the `[REQUEST: ...]` anchor and the reference material (date, web results, read pages, service notes) are placed BEFORE the person's question, so the request is the last text the model reads (group anchoring, 02.12.2026). Set `0` to restore the pre-02.12 layout of the request block and of the evidence order. Not covered by the switch, by design: the `background` / `Lumen to @author` history labels, bracket neutralization of forged labels and markers, and the search planner preferring an addressed line over group background — these are markup and correctness fixes, not layout. Read at import — restart the Space after changing it. |
| `STOP_BUTTON_ENABLED` | `True` in code | The square stop control is always enabled in production: a reply-keyboard `■` in private chats and an inline `■` button on the live status/answer bubble in groups (callback `stop:<chat>:<token>`); the old environment switch cannot disable it. Permissions are the same as `/stop`: the question author or `OWNER_ID`, with anonymous/fake senders denied. In private chats cleanup sends and deletes one short service message carrying `ReplyKeyboardRemove` (a visible `.` may flash briefly and can remain if the delete call fails); the owner must run the live smoke test after deployment. |
| `STOP_COMMAND_ENABLED` | `1` | Enables the `/stop` command (audit 16.11.2026). The command sets a per-chat flag; the streaming loop checks it before and after every piece, keeps the partial answer (it is written to history with `state.interrupted`), appends the localized stopped note and does not trigger auto-continue. Only the question's author or `OWNER_ID` can stop; a foreign `/stop` is ignored silently. The command is not in the `/` menu, like `/help`. Switching it off disables only the command handler: the square stop controls above still stop the stream. |
| `WEB_SEARCH_ENABLED` | `1` | Free external snippets for every fresh-info request, regardless of whether the route contains a grounded Gemini model. News queries merge DuckDuckGo with Google News (freshness-filtered, publication dates included). Set to `0`/`false`/`no`/`off` (plus restart) to answer from knowledge with an honest "without live search" note instead. |
| `WEB_SEARCH_DAILY_LIMIT` (code, `lumen/search.py`) | `300` | Process-wide ceiling on calls to the external search layer per quota day, shown in `/stats`. Derived: 250 answers/day, 15-20 % freshness-flagged (production share, NOT measured in this repo: `eval/search_trigger_corpus.py` is a hand-picked detector line-up, it measures correctness of the detector, not traffic). Since the 16.11.2026 parity change `medium` allows two loop searches, so a fresh answer typically counts 2-3 calls, 4-6 when the post-hoc retry also fires and up to 8 in the worst case (`[[SEARCH]]` re-runs the phase) = 80-600 calls a day at that share; 300 stays as the anti-abuse ceiling measured against DuckDuckGo/Bing, not as a budget expectation, and a busy day can now reach it sooner; the honest "without live search" note covers the tail. One `WEB_SEARCH_DAILY_LIMIT` unit is not one HTTP request: a single call fans out to up to 19 HTTP requests across Wikidata, DuckDuckGo, Bing and the news feeds, so 300 is a deliberately coarse outer boundary; the owner's 17.11.2026 decision is to keep it and watch real logs rather than lower it blind. 300 is not a budget expectation but the point above which DuckDuckGo/Bing start treating the container IP as abuse (DDG lite already returned nothing on most queries 12.11.2026). Past the ceiling the search answers empty, which the existing honest "without live search" note already handles. |
| `WEB_SEARCH_TIMEOUT_SEC` | `6s` | Cap for ONE external search call (the loop gets one per planned query, bounded by `AGENT_MAX_SEARCHES`). Sources are queried in parallel inside it — DuckDuckGo lite and its HTML endpoint, both Wikipedia forms, the news feeds — so the phase costs one network round, not a queue (sequential fallbacks took 4s+3s, measured 11.11.2026). The Wikidata office-holder lookup gets a smaller hardcoded slice inside it (`_LEADER_BUDGET_SEC = 3s` in `lumen/search.py`): its candidate loop is the one layer that can run many requests in a row, and without the cap a compound question waited the full 6s (measured 11.11.2026).
| `WEB_SEARCH_MAX_RESULTS` | `5` | How many results are attached to the prompt on the ordinary one-fact path (each snippet capped at 300 chars, the whole block at 2000 — `_BLOCK_MAX_CHARS` in `lumen/search.py`, cut on whole lines so a URL is never truncated). The agent loop uses `WEB_SEARCH_AGENT_MAX_RESULTS` and a wider block instead.
| `WEB_SEARCH_AGENT_MAX_RESULTS` | `8` | Evidence rows for the model-driven loop; the block grows to 3600 characters and each snippet to 350, because a comparison needs both objects and their specs.
| `WEB_SEARCH_FACT_APIS` | `1` | Exact-fact layer: Wikipedia for who/what questions, Wikidata for the current office holder with the start date of the appointment (P488 chairperson, P6 head of government, P169 CEO), CoinGecko for crypto, exchangerate-api for FX, open-meteo for weather. Reference answers are cached in-process for 15 minutes, 64 entries (`_REFERENCE_CACHE_TTL_SEC`), and fetched with a descriptive User-Agent, because Wikimedia counts requests, not volume, and answers a burst of anonymous queries with 429. Keyless and free; set to `0`/`false`/`no`/`off` (plus restart) to keep only news and web layers.
| `TAVILY_API_KEY` / `BRAVE_API_KEY` / `EXA_API_KEY` / `YOUTUBE_API_KEY` | empty | Keys for the optional keyed layers. Tavily/Exa/Brave are general web (`SEARCH_API_PROVIDER`); YouTube enables the free `search.list` layer for video intent. Read at call time, not at import. Without a key the layer is absent and the other sources run as before. Free tiers: Tavily Researcher 1,000 credits/month (basic search = 1 credit), Exa Starter $10/month of credits (`lite` + highlights), Brave $5/month credit = 1,000 requests and a card is required, YouTube 100 `search.list` calls/day in a separate free bucket. The caps are `SEARCH_API_DAILY_LIMIT`, `SEARCH_API_MONTHLY_LIMIT`, `SEARCH_API_USER_DAILY_LIMIT`; Steam and Stack Exchange are keyless. |
| `GEMINI_AGENT_TURN_ENABLED` | `0` | Runs the same agentic search loop on the Gemini reserve when the route has no Munito head (Munito off or at its ceiling): the model writes `web_search` queries as Gemini function calls, the bot executes them and appends function responses, and the collected snippets reach the answer through the usual prompt block. Off by default: the SDK shapes are pinned by tests, but no live function-calling run on the reserve head has been done yet (audit 16.11.2026). |
| `READ_PAGE_ENABLED` | `1` | Lets the agent read a full page through the proxy's `/read` route when a snippet is not enough (audit 16.11.2026). Only URLs that already appeared in the person's message, in this turn's search results or in an already read page are fetched (Claude's provenance rule); the text is appended to the prompt as untrusted data. Without a configured proxy or with the switch off the tool is not offered at all. A `401`/`404` from the relay (older revision) pauses the tool for 30 minutes in-process, then it retries. |
| `READ_PAGE_AUTO` | `1` | Read one top result automatically when the evidence phase has three snippets or fewer, no page yet, at least 12 seconds left and a free personal read slot. It uses the same provenance and quota as a model-requested read; `0` restores model-only reading. |
| `READ_PAGE_MAX_PER_TURN` | `2` | Page reads per agent turn; each read also needs time left in the evidence phase. |
| `READ_PAGE_MAX_CHARS` | `6000` | Text kept from one page before it reaches the prompt (≈2000 tokens); scripts, styles and tags are stripped first. |
| `READ_PAGE_USER_DAILY_LIMIT` | `10` | Per-person share of the reading ceiling, counted by the message author (`_LOG_USER`), so one person cannot burn the shared 75 in an afternoon. The share is reserved before the first await; failure, cancellation or empty extracted text refunds it. |
| `READ_PAGE_DAILY_LIMIT` | `75` | Process-wide daily ceiling on page-read attempts, same quota day as search. A failed read still consumes one global attempt to protect relay traffic. Derived: 250 answers/day × 15-20 % fresh × 1-2 reads = 40-100; 75 stays under the shared Deno traffic budget. |
| `READ_PAGE_TIMEOUT_SEC` | `10s` | One page read; the relay kills an upstream at 15 s and caps the body at 2 MB. |
| `SEARCH_API_DAILY_LIMIT` | provider default | Daily ceiling for the keyed search provider, counted separately from `WEB_SEARCH_DAILY_LIMIT`. Defaults follow the free tariff: `tavily` 30/day (900/month of 1,000 credits), `brave` 30 (900 of 1,000 requests), `exa` 40 (1,200 of about 2,500 lite searches). In memory; shown in `/stats`. Past it the no-key layers serve as before. |
| `SEARCH_API_MONTHLY_LIMIT` | provider default | Monthly hard ceiling for the keyed provider (`tavily` 900, `brave` 900, `exa` 1,200). The free plans are monthly, so a daily cap alone either leaves credits unused or exhausts the month early. The counter is stored in `GLOBAL_QUOTA.search_api_usage` and survives a redeploy; the owner is not exempt from this shared ceiling. |
| `SEARCH_API_USER_DAILY_LIMIT` | 10 | Per-person daily ceiling for the keyed provider, on top of the daily and monthly caps. A careful two-object comparison uses two general queries and up to two official-site queries; ten leaves room for a second comparison. The owner (`OWNER_ID`) bypasses this personal cap but not the shared day or month. In memory, resets with the quota day. |
| `SEARCH_API_PROVIDER` | empty | Which keyed agentic search API to use: `tavily`, `brave` or `exa`. Empty means auto-detect from whichever key is present; no key means the scraping layers only. On the owner's Space it is set to `tavily` with `TAVILY_API_KEY` in Secrets (16.11.2026). |
| `YOUTUBE_DAILY_LIMIT` | `80` | Shared daily cap on the YouTube `search.list` layer. The free bucket is 100 calls/day; 80 leaves a reserve for retries and owner checks. |
| `YOUTUBE_USER_DAILY_LIMIT` | `5` | Per-person daily cap on the YouTube layer; the owner bypasses it but not the shared 80. |

## Timeouts, rate limiting & routing budgets

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_REQUEST_TIMEOUT` | `45s` | Timeout for HTTP calls to the Telegram API. |
| `TELEGRAM_AI_TIMEOUT` | `45s` | Budget for the Gemini retry after `MALFORMED_FUNCTION_CALL` inside the main chat route (capped by the remaining `ROUTE_TOTAL_BUDGET_SEC`). Not used by `/tts` — that lives on `TTS_SYNTH_TIMEOUT_SEC`. |
| `TELEGRAM_MEDIA_TIMEOUT` | `25s` | Base timeout for media transfers. TikTok uploads derive their own budget from the payload (`25 s + ~1 s per MiB`, capped at 180 s), because 25 s cuts a normal large video at about 16 Mbit/s. The derived value is also passed to aiogram as the per-request `request_timeout`, so the session's fixed 30 s total does not silently cap it; on those requests aiogram replaces the whole timeout object, so the session's `connect`/`sock_read` defaults do not apply. |
| `TELEGRAM_DOWNLOAD_MAX_BYTES` | `20971520` (20 MB) | Cap on a single Telegram download (Bot API doesn't serve bigger files via `getFile`); bigger files are refused before downloading with an honest user-facing message. |
| `MEDIA_GLOBAL_CONCURRENCY` | `2` | Process-wide cap on simultaneous media downloads (Telegram files, TikTok music/video/slides). Bounds peak memory across chats; per-file caps still apply. |
| `TELEGRAM_GET_FILE_TIMEOUT` | `15s` | Timeout for the `getFile` metadata call before a download. |
| `TELEGRAM_FLOOD_SLEEP_MAX_SEC` | `10s` | Cap on a single `RetryAfter` sleep in Telegram calls, so a long flood-wait cannot hold the chat lock past the route budget. A `retries=0` caller (TikTok sends, profile reads/writes, the stop-control send) also clips the wait and the retry timeout to the remaining message budget and skips the extra attempt when 0.05 s or less of the budget remains. |
| `TTS_MAX_CHARS` | `800` | Size of one `/tts` synthesis chunk; up to `TTS_MAX_PARTS` (5) chunks are synthesized, so the accepted maximum is `TTS_MAX_CHARS × TTS_MAX_PARTS` (4000 by default). |
| `TTS_SYNTH_TIMEOUT_SEC` | `60s` | Timeout for a single TTS synthesis call. Also passed into the SDK as `http_options.timeout`, so a hung provider cannot hold the chat lock. |
| `TTS_TOTAL_BUDGET_SEC` | `240s` | Total deadline for all chunks of one multi-chunk TTS request; past it the text is cut and the user is told only the beginning was voiced. |
| `RATE_LIMIT_MAX_REQUESTS` | `5` | Max requests per user within `RATE_LIMIT_WINDOW_SEC`. |
| `RATE_LIMIT_WINDOW_SEC` | `30s` | Sliding window width for rate limiting. |
| `DAILY_USER_MESSAGE_LIMIT` | `30` | Max model answers per user per day (day boundary: midnight America/Los_Angeles, same as quota). Only successful model answers count; `/reset`/`/settings`/`/start`, failed calls and limit denials don't. `OWNER_ID` is unlimited. |
| `DAILY_USER_GEMINI_LIMIT` | `5` | Of the above, max answers that actually went through Gemini (links, YouTube, video/audio, native grounding). Past it, links/YouTube/video are refused; text and freshness queries are served via Munito, and external search snippets still run for them. The "answered without search" note appears only if that external search also returns nothing. Since 05.11.2026 a Gemini answer counts here again whatever headed the route: the case where it did not was Gemma, which kept answering after this limit off a separate big quota (audit 27.10.2026) and was deleted with the legacy providers. |
| `DAILY_USER_TTS_LIMIT` | `5` | Max `/tts` voicings per user per day (counts toward `DAILY_USER_MESSAGE_LIMIT` too). |
| `DAILY_USER_DRAW_LIMIT` | `5` | Max `/draw` images per user per day (counts toward `DAILY_USER_MESSAGE_LIMIT` too). 5 rather than 3 because drawing is iterative (one picture plus retries) and the scarce resource is guarded by `IMAGE_DAILY_LIMIT`, not by this number. |
| `ROUTE_MODEL_TIMEOUT_SEC` | `22s` | Timeout for a single attempt at a single model. No retries: any failure moves straight to the next model. |
| `QUARANTINE_WINDOW_SEC` | `900` | How long a quarantined model stays out of the route (floor 60 s; a non-numeric value falls back to 900 with a log warning instead of crashing the import, in-memory only). The entry is keyed by the quota day, so the real ceiling is the smaller of the window and the time left in that day. The window starts at the FIRST bad answer counted, not at the moment the threshold is reached — so three bad answers spread over more than this window never quarantine anyone. A new quota day also discards the counter. |
| `MODEL_QUARANTINE_BAD_LIMIT` | `3` | How many bad answers (empty or garbled) inside one `QUARANTINE_WINDOW_SEC` window put a model in temporary quarantine. A good answer drops the whole entry — that lifts an active ban, not only the counter. One person contributes at most `limit - 1` of them, across all their chats (since the 16.11.2026 audit the contribution is keyed by the message author, not by the chat; two chats of one person used to count as two sources), so three bored users are needed, not one; the last available model of a route is never quarantined. In-memory only. |
| `ROUTE_TOTAL_BUDGET_SEC` | `40s` | Total time budget for the whole routing chain of one message, across all providers (Gemini and Munito). |
| `MESSAGE_TOTAL_BUDGET_SEC` | `90s` | Ceiling for one message end to end (chat lock wait, external search, routing and post-hoc retry); each stage takes the smaller of its own timeout and the remaining message budget. Since 16.11.2026 the live-stream extension is clamped by this ceiling too: a stream cannot outlive it (`lumen.streaming._stream_deadline`), which the code previously missed. |
| `DRAW_TOTAL_BUDGET_SEC` | `120s` | Same idea, for the `/draw` chain across image providers (including the wait for a free generation slot). |
| `IMAGE_DAILY_LIMIT` | `80` | Process-wide cap on generated images per quota day. Headroom under the ~96 images FLUX.2-klein-4b allows for 10,000 free Neurons (edits also pay ~21 Neurons per input megapixel); the refusal is actually driven by `IMAGE_DAILY_NEURONS`: no code path compares the picture count with 80, so this value only sizes the refusal text and the `/stats` line (review 30.11.2026, round 20). A picture the provider refused on content moderation counts too: the model computed it before the filter rejected the output, so the Neurons are already gone (review 10.11.2026). |
| `IMAGE_DAILY_NEURONS` | `8300` | The enforced image budget, counted in provider Neurons rather than pictures (audit 16.11.2026: a 12 MP edit weighs ≈ 3.4 units of 104.2 Neurons, so 80 pictures could burn the 10,000-Neuron free tier at the 28th heavy edit while `/stats` looked healthy). 80 * 104.2 = 8336, so 8300 admits 79 pictures of full weight and refuses the 80th (measured in round 20, 30.11.2026); an old snapshot without weights is counted as `used × 104.2`. `IMAGE_DAILY_LIMIT` stays the picture count shown to people and in `/stats`. |
| `IMAGE_GLOBAL_CONCURRENCY` | `2` | Simultaneous generations across all chats. Each accepted image is capped at `IMAGE_MAX_BYTES`, so without this parallel `/draw` calls had no memory ceiling. |
| `IMAGE_QUEUE_TIMEOUT_SEC` | `10s` | How long a `/draw` waits for a free generation slot before saying the service is busy. Deliberately far below `DRAW_TOTAL_BUDGET_SEC`: a person gives up on a picture sooner than a queue would serve it. |
| `DRAW_EDIT_CONTEXT_TTL_SEC` | `600s` | After a generated picture, weak edit verbs ("add a star", "remove the text") apply to that picture without replying to it. Past the window such phrases go to the normal text model, so "make me coffee" never paints over an old photo. |
| `IMAGE_PROVIDER_COOLDOWN_SEC` | `60` | Pause after a provider answers 429 or 402 `FREE_LIMIT`, returns a 5xx through the relay, or hangs/fails at the network level; the provider's own `Retry-After` wins if it is longer. A refusal by content moderation is not a network failure and never parks the provider. Per provider, so the other one keeps working. |
| `IMAGE_ATTEMPT_TIMEOUT_SEC` | `20s` | Timeout for one image provider attempt, well below `DRAW_TOTAL_BUDGET_SEC`: an unreachable host otherwise charged every user the full wait before the reserve answered. |
| `DRAW_PROMPT_PREP_TIMEOUT_SEC` | `12s` | Timeout for rewriting a draw request into a finished image prompt for the provider (ChatGPT parity, 10.11.2026): generation gets a detailed English description, an edit stays an instruction. On failure, timeout or too little budget the user's own wording is sent unchanged. Cap measured from the Space 10.11.2026: a short Munito request answers in 6-9 s, and the old 8 s cut off a real 8.3 s reply, drawing the raw phrase instead. |
| `IMAGE_DESC_DAILY_LIMIT` (code, `lumen/commands.py`) | `120` | Daily cap on the service calls that prepare image descriptions (rewrite, context resolution). They are `service=True` and stay out of model quotas, so without their own cap a heavy draw day could spend `MUNITO_DAILY_LIMIT` on prompts instead of answers; past the cap the picture is still drawn from the user's own wording (review 10.11.2026). |
| `DRAW_CONTEXT_TIMEOUT_SEC` | `10s` | Timeout for the single short question that resolves a picture request from the chat history — anaphoric «нарисуй это» and requests that name no artifact at all («хочу увидеть кота на луне», «imagine a city on the moon»). `NONE`, an error or no budget left means the message goes to the text model unchanged. 6 s timed out twice in production on 10.11.2026 (`Description call failed (Munito network error: TimeoutError())`), which left «хочу увидеть кота на луне» as a plain text answer. |
| `DRAW_TRANSLATE_TIMEOUT_SEC` | `12s` | Timeout for translating a non-Latin draw prompt to English before generation (sana turns Cyrillic into `?` while parsing the URL, proven 09.11.2026). A failed translation keeps the original prompt; Latin prompts skip the call. |
| `CHAT_LOCK_TIMEOUT_SEC` | `45s` | How long an incoming message waits for that chat's lock before replying "busy". Deliberately shorter than `DRAW_TOTAL_BUDGET_SEC`: a second message during a long drawing gets "busy" instead of hanging. Shared by normal messages, pick-buttons and albums. |
| `STREAM_CHUNK_TIMEOUT_SEC` | `30s` | Timeout waiting for the next streamed chunk, shared by the Gemini and Munito stream generators. |
| `FIRST_CHUNK_TIMEOUT_SEC` | `5s` | Floor for waiting on the *first* streamed chunk. The real limit adapts per model (`max(floor, EMA × 2.5)`, see `lumen/model_speed.py`): a usually-fast model hanging once is abandoned early. It only ever shortens the wait — the per-chunk `STREAM_CHUNK_TIMEOUT_SEC` inside the generators remains the ceiling, so the effective first-chunk limit is the minimum of the two. |
| `STREAM_EDIT_MIN_INTERVAL_SEC` | `0.3s` | Per-chat edit budget in private chats: one slot for *any* edit (status ticker, streaming painter, final edits), taken through `lumen.typing_pace.take_edit_slot`. Before 11.11.2026 each of them throttled itself, which summed to ~3 edits/second on one message and produced 429 and flicker. |
| `STREAM_EDIT_MIN_INTERVAL_GROUP_SEC` | `1.8s` | The same budget in groups, where one animation would otherwise eat the chat's edit quota for everyone. |
| `STREAM_PAINT_TICK_SEC` | `0.55s` | Interval of the streaming painter: text is revealed on a timer rather than on chunk arrival, so a fast backend still looks like typing and a slow one does not stall the bubble. Claude's reveal pace is approximated from public recordings (about 50-100 ms per step, not measured here); Telegram tolerates about one edit per second per message (observed in production 11.11.2026). |
| `STREAM_PAINT_TICK_GROUP_SEC` | `1.8s` | Painter interval in groups. |
| `STREAM_TYPING_STEP_RTT_SEC` | `0.7s` | Round trip of one edit through the relay, added to `STREAM_TYPING_TICK_SEC` to get the real wall-clock length of a catch-up step; the catch-up ceiling is divided by that sum, because budgeting only the sleeps let a 20 s tail run ~40 s past the message deadline (review 11.11.2026). |
| `STREAM_TYPING_TICK_SEC` | `0.5s` | Interval between steps of the post-stream "catch-up" reveal; combined with `STREAM_TYPING_STEP_RTT_SEC`, it sets the real step duration used by the integer tick budget. |
| `STREAM_ROUTE_MAX_SEC` | `55s` | Ceiling for one streamed answer. While chunks keep arriving the route budget is extended up to this value instead of cutting at `ROUTE_TOTAL_BUDGET_SEC` — production 11.11.2026 severed a 5700-character answer at 35 s and the user read «Соединение прервалось». The extension is additionally clamped by the remaining `MESSAGE_TOTAL_BUDGET_SEC` (audit 16.11.2026), so a stream never outlives the message ceiling. Kept under the relay's own 60 s upstream inactivity timeout, so a stream still cannot outlive a stalled relay connection. |
| `STREAM_ROUTE_STALL_GRACE_SEC` | `20s` | How long a stream may go without a new chunk before the extension runs out and the budget cut applies. |
| `_CONTINUE_MIN_BUDGET_SEC` (hardcoded, `lumen/message_core.py`) | `12s` | Minimum time left in the message budget for the bot to auto-continue an answer that the stream cut mid-sentence; below it the partial answer is left with the interruption note instead of a doomed second pass. |
| hardcoded in `lumen/security.py` | `_EMOJI_MAX_PER_ANSWER = 2`, `_EMOJI_MAX_LEGEND = 5`, `_LANG_MIX_MIN_NONLATIN_WORDS = 5`, `_LANG_MIX_MIN_NONLATIN_SHARE = 0.6` | The answer-style polish ceilings (layer 6 of the injection/identity section in [SECURITY_MODEL.md](SECURITY_MODEL.md#defense-layers)): 2 decorative emoji per reply is the persona norm from `lumen/system_prompt.py`, 5 is the legend allowance («🔍 — search»), and the language-mix scrub only fires in a sentence with at least 5 words of a non-Latin script where 60%+ of the letters are non-Latin, so English and German answers and Russian text full of terms are left alone. |
| hardcoded in `lumen/typing_pace.py` | `DISPLAY_MAX_CHARS_PER_SEC = 110`, `_CATCHUP_SMOOTH_MIN_CHARS = 60` | Caps how fast text may *appear*, separately from how fast it arrives. Measured SSE chunks of 200+ characters pushed the estimated pace to the 260 chars/s ceiling, so the reveal boundary caught up with the buffer in one frame and the answer landed as 1-3 edits (`[stream] smoothness frames=1 max_step=2 chars=322`, prod 11.11.2026). Claude prints steadily; the cap and the 60-character tail step restore that. |
| `STREAM_TYPING_MAX_CATCHUP_GROUP_SEC` | `8s` | The same catch-up ceiling in group chats, where the chat lock is shared by everyone in the room: 20 s of one person's long tail would keep the others waiting. |
| `STREAM_TYPING_MAX_CATCHUP_SEC` | `20s` | Wall-clock ceiling for the post-stream catch-up reveal; the integer tick budget is `floor(this / (STREAM_TYPING_TICK_SEC + STREAM_TYPING_STEP_RTT_SEC))`, further clamped by the remaining message budget. It replaces `STREAM_TYPING_MAX_CATCHUP_TICKS = 8`, whose fixed tick count made a long tail land in 300-500-character jumps (measured 11.11.2026 on a 6201-character answer). |
| `HISTORY_SUMMARY_BUDGET_SEC` | `30s` | Cap for history summarization on overflow; beyond it the history is cut plainly instead of holding the chat lock. |
| `RICH_MESSAGES_ENABLED` | `1` | Send final answers via `sendRichMessage` (Bot API 10.1+: real tables, headings, math). Any failure falls back to plain HTML automatically; streaming edits always use HTML. Set to `0` (plus restart) to force legacy HTML if rendering breaks on old clients. |
| `PICK_BUTTONS_ENABLED` | `1` | Show clarifying buttons for short taste requests without details ("посоветуй фильм"). Set to `0` (plus restart) to answer such requests as plain text instead. |
| `PICK_TTL_SEC` | `300s` | How long pick buttons stay valid. Expired taps on a still-known request reissue the buttons once; anything older answers with a "buttons expired, write in text" notice. |
| `MAX_PENDING_PICKS` | `500` | Cap on simultaneously stored pick-button questions; the oldest are dropped past it (memory only, they do not survive a restart). |
| `MAX_RATE_LIMIT_KEYS` | `20000` | Cap on tracked per-user rate-limit keys; prevents unbounded growth of the in-memory tracker. |
| `INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC` | `10s` | How long shutdown waits for in-flight update tasks before cancelling the rest. |

## TikTok downloader

| Variable | Default | Purpose |
|---|---|---|
| `TIKTOK_DOWNLOAD_MAX_BYTES` | `75 MB` | Hard cap on any single downloaded TikTok file (video, slide, cover or music), aborted mid-stream if exceeded. |
| `TIKTOK_SLIDESHOW_MAX_BYTES` | `200 MB` | Total RAM cap for one slideshow post; slides past it are skipped (a typical post is under 50 MB). |
| `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY` | `8` | Max slideshow slide tasks in flight. Every slide also takes the shared `MEDIA_GLOBAL_CONCURRENCY` slot, so real parallel downloads are `min(8, MEDIA_GLOBAL_CONCURRENCY)` — 2 at defaults. |
| `TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY` | `2` | Max "live" video slides probed at once in a slideshow — each one runs `ffprobe` and `ffmpeg` in parallel, so the real process ceiling is twice this. The same semaphore also caps the music cover resize and audio duration probe, so concurrent music sends cannot spawn subprocesses outside this ceiling. |
| `TIKTOK_GROUP_REQUIRE_MENTION` | `0` | Set to `1` so TikTok links in groups without addressing the bot are only recorded as background instead of downloaded. |

## Memory and photo context

| Variable | Default | Purpose |
|---|---|---|
| `PHOTO_CONTEXT_WINDOW` | `30` | Recent-message window searched for photos attached as context. `0` disables attaching past photos completely. |
| `PHOTO_CONTEXT_MAX` | `2` | Recent photos attached to an ordinary turn. `0` means none; a turn that points at media still attaches up to `PHOTO_CONTEXT_MAX_REFERENCED`, so switch it to `0` too (or `PHOTO_CONTEXT_WINDOW=0`) to disable photo context completely. |
| `PHOTO_CONTEXT_MAX_REFERENCED` | `4` | Recent photos attached when the message explicitly refers to media. Extra photos cost image tokens and one Telegram download each. |

Parsing of all three: an empty or non-numeric value falls back to the default, a negative one is clamped to `0` (`lumen.memory._env_positive`), so `0` is the kill switch for each row above.

Related limits with no environment knob: the follow-up instruction window `PENDING_INSTRUCTION_WINDOW_SEC` = 300 s and `PENDING_INSTRUCTION_WINDOW_MSGS` = 3 (`lumen/memory.py`), the per-user photo history `MAX_MEDIA_RECENT_IDS` = 8 and `MAX_MEDIA_BUCKETS_PER_CHAT` = 500 (`lumen/chat_state.py`), and the six-message window an edit reference searches (`window=6` in `lumen/media_flow.py`).

## Persistent storage

| Variable | Default | Purpose |
|---|---|---|
| `STATE_DIR` | `/app` | Where `chat_state`/`global_quota` files live if Upstash isn't configured. This is the container's ephemeral disk (see [Known limitations](../README.md#known-limitations)). Falls back to a temp directory if not writable. |
| `STATE_FLUSH_CONCURRENCY` | `10` | Max concurrent background writes to storage per flush cycle. |
| `UPSTASH_REDIS_REST_URL` | — | Upstash Redis REST URL. Set together with the token below to persist state across redeploys. |
| `UPSTASH_REDIS_REST_TOKEN` | — | Upstash Redis REST token. |

Setup: create a free database at [upstash.com](https://upstash.com), grab the REST URL and token from the database page, add them as Space secrets, and redeploy. The free tier is 256 MB / 500,000 commands per month, no card required (limits as of 06.10.2026).

## Hardcoded limits (not environment variables)

These ceilings are fixed in code; change them only with a code edit:

| Constant | Value | Purpose |
|---|---|---|
| `FLUSH_INTERVAL_SEC` | `10` | Period of the background state-flush cycle. |
| `MAX_CHAT_LIMIT` / `PRUNED_CHAT_TARGET` | `5000` / `4500` | Chat-count ceiling and prune target. |
| `_MAX_UNRESOLVED_CHAT_IDS` / `_DELETED_CHAT_IDS_CAP` | `5000` / `5000` | Caps for the replacement journal's unresolved ids and the in-memory tombstone of deleted chats. |
| `MAX_KNOWN_SENDERS_PER_CHAT` | `500` | Sender-name directory per chat used by ban-target resolution. |
| `MAX_TOTAL_MEMORY_MESSAGES` | `200` | Max stored messages per chat, group background included. |
| `MAX_USER_DAILY_KEYS` (code, `lumen/quotas.py`) | `20000` | Capacity of the per-user daily quota bucket; new users are refused when every slot holds usage. |
| `MAX_TRACE_CONSENT_ENTRIES` (code, `lumen/chat_state.py`) | `5000` per map | Cap for the trace opt-out and clean-after maps; the trim keeps the newest decisions, and an evicted opt-out still fails closed from the chat snapshot. |
| `QUOTA_RATE_LIMIT_COOLDOWN_SEC` | `600` | Cooldown after a rate-limit hit. |
| `HISTORY_SUMMARIZE_KEEP` | `150` | Recent messages kept verbatim when older history is summarized. |
| `MAX_MEMORY_PENDING` | `400` | Messages waiting for a failed summary before the oldest are dropped. |
| `MEMORY_SUMMARY_RETRY_SEC` | `60` | Delay between retries of a failed summary. |
| `TG_MAX_LEN` | `4096` | Telegram message limit in UTF-16 code units; chunking and HTML fit are measured against it. |
| `TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES` | `50 MB` | Telegram upload ceiling; bigger variants are skipped before downloading. |
| `WEBHOOK_MAX_BODY_BYTES` | `512 KB` | Biggest accepted webhook update body. |
| `WEBHOOK_MAX_INFLIGHT_TASKS` | `100` | Max background update tasks; overflow asks Telegram to retry (503). |
| `IMAGE_MAX_BYTES` | `30 MB` | Biggest accepted generated image, checked while streaming (a lying `Content-Length` does not pass). |
| `IMAGE_PROMPT_MAX_CHARS` | `600` | Prompt length both image providers accept; longer descriptions are cut and the user is told in the photo caption. |
| `TIKWM_JSON_MAX_BYTES` | `1 MB` | Biggest accepted TikWM metadata body (not the 75 MB media cap). |
| `MIN_PROXY_SECRET_LENGTH` | `32` | Shortest accepted proxy secret. The proxy enforces it as a constant; the bot enforces the same floor inline (min 32 printable ASCII characters without spaces, `lumen/telegram_transport.py`). |
| `_TABLE_SEP_MAX_LEN` | `500` | Widest table-separator line passed to the separator regex. |
| `evidence_phase_budget_sec` + `_STEP_CALL_MAX_SEC` (code, `lumen/agent.py`) | 44 s at `medium` (2 searches), 45 s at `high`/`xhigh` (3 searches) (hard cap `_PHASE_HARD_CAP_SEC`); one planning call takes at most 16 s | The evidence phase runs before `ROUTE_TOTAL_BUDGET_SEC` exists, so it carries its own ceiling: per planned search one planning call plus one external search. A single call may now borrow the whole phase left minus `WEB_SEARCH_TIMEOUT_SEC`, capped at 16 s (the same figure one model attempt gets in the route): production 13.11.2026 showed 2 of 5 planning calls hitting the previous flat 8 s, which killed the loop before it ever searched. |
| `_MAX_CHAT_LOCK_WAITERS` / `_MAX_CHAT_LOCK_BACKGROUND_WAITERS` | `3` / `20` | Max messages of one chat that may wait for the per-chat lock at once; the rest get "busy" immediately so other chats are not starved. Passive background has its own, larger counter. |
| `_SEEN_UPDATE_IDS_MAX` (code, `lumen/admin.py`) | `2000` | Webhook deduplication window: how many recent `update_id` values are remembered. |
| `MAX_BAN_META_ENTRIES` / `BAN_REASON_MAX_LEN` (code, `lumen/quotas.py`, `lumen/chat_state.py`) | `10000` / `512` | Ban annotation cap and the longest stored reason. |
| `SETTINGS_VIEW_MAX_REQUESTS` (code, `lumen/limits.py`) | `15` per `RATE_LIMIT_WINDOW_SEC` | Hardcoded wider window for `/settings` navigation; language, memory and privacy changes keep `RATE_LIMIT_MAX_REQUESTS`/`RATE_LIMIT_WINDOW_SEC`. |
| `TIKTOK_SLIDESHOW_MAX_ITEMS` | `35` | TikTok slides per post cap (Telegram sends 10 per media group). |
| `_ALBUM_EXTRA_MAX_BYTES` | `100 MB` | Cap on the combined size of extra files in a photo album. |
| `_ALBUM_FETCH_CONCURRENCY` | `3` | Parallel downloads inside one album. |
| Bot API profile caps (`profile_name` / `profile_short` / `profile_description`) | `64` / `120` / `500` | Field lengths Telegram accepts for the bot profile. Code does not re-check them — `test_profile_strings_fit_telegram_limits` does; above a cap the `setMy*` call answers 400 and the profile silently keeps the old text. |
| `PROFILE_LANGS` | `COMMAND_LOCALES` + default (24) | Locales the profile is registered for. Kept equal to the command menu on purpose: a subset left Thai, Urdu and Zulu users with an English «About this bot» under translated commands (11.11.2026). |

## Observability

| Variable | Default | Purpose |
|---|---|---|
| `SENTRY_DSN` | — | Enables Sentry error tracking if set. Local variables, source lines around a frame, request headers and bodies, cookies, query strings, and breadcrumbs are not collected (they can contain prompts/history). Free-form exception/log text is redacted to type + numeric HTTP status, known secrets are scrubbed, and tracing, trace propagation, session telemetry, and Google GenAI auto-capture are disabled. |
| `BOT_LOG_PATH` | `/app/bot.log` | Log file path. Mainly relevant for tests; leave it alone in production. |
| `LOG_LEVEL` | `INFO` | Standard logging level (`DEBUG`/`INFO`/`WARNING`/...). Values above `ERROR` also silence Sentry and print a startup warning; aiogram is pinned to `INFO`, so `DEBUG` does not dump full update text. |
| `LUMEN_BUILD_VERSION` / `BUILD_VERSION` / `GIT_COMMIT` / `COMMIT_SHA` | — | Optional build stamp for `/stats`: the first non-empty value wins, truncated to 12 characters. Without one `/stats` falls back to `git rev-parse --short HEAD`, computed once per process. |
| `DIAG_TOTAL_BUDGET_SEC` | `25s` | Total budget for the `/diag` network check across all probed hosts, so a hanging host cannot hang the diagnostic. |
| `DEV_TRACE_PATH` | `<BOT_LOG_PATH dir>/devtrace.jsonl` | Where the diagnostic trace lives (inbound messages and commands, answers, passive group background, failures). Schema v2 stores salted hashes of chat and user ids, an event id, the exact UTC time, provider and model, search diagnostics (`search_mode`, `static_fingerprint`, `prompt_version`, coarse memory/layout flags on answers), and folds `@handles` and emails into placeholders; the numeric chat id is not written at all, so records group by the salted chat hash, and real usernames are not stored. Collection is on by default; in DMs anyone, in groups admins/creator/owner can stop it in `/settings`. A quota-store failure fails closed; a missing quota snapshot with existing chats is treated as unknown consent and also records nothing. The file holds chat texts, so it is excluded from git and Docker. Language and the memory pause flag are chat-snapshot fields, not trace consent: they live in the chat snapshot (`<chat_id>.json` or `lumen:chat:<id>`). |
| `DEV_TRACE_MAX_BYTES` | `20 MB` | File size cap before rotation; three numbered backups are kept (`.1` newest, `.3` oldest), and `read_tail` / `read_since` read across them. |
| `DEV_TRACE_SALT` | derived from `ADMIN_SECRET_SEED` | Salt for the trace's id hashes. Set it separately to keep hashes stable when the admin seed rotates; it is registered in `_SECRET_NAMES` so it never reaches logs. |

Sentry setup: create a free Python project at [sentry.io](https://sentry.io) (Developer tier: 5,000 events/month as of 06.10.2026), copy the DSN from the project settings, and add it as a Space secret.

## Headless dev server

Dev-only server used by [eval/headless](../eval/headless/runner.py). It never runs on a Space: with `SPACE_ID` or `SPACE_HOST` set, startup raises instead of binding.

| Variable | Default | Purpose |
|---|---|---|
| `LUMEN_HEADLESS` | off | Enables the loopback-only server for a headless scenario. Use `eval/headless/runner.py`; the internal `eval/headless/bot_entry.py` entrypoint is refused outside the runner because endpoints must be patched and loopback guards installed, and loopback `HEADLESS_SERVER_URL`, `TELEGRAM_API_BASE_URL` and `MUNITO_BASE_URL` are required. |
| `HEADLESS_RUNNER` | — | Internal marker set to `1` by `eval/headless/runner.py`; `bot_entry.py` refuses to start without it. |
| `LUMEN_HEADLESS_HOST` | `127.0.0.1` | Bind address for the headless server; only `127.0.0.1` and `localhost` are accepted (the shared connectors use IPv4). |
| `LUMEN_HEADLESS_PORT` | `7860` | Bind port for the headless server. |
| `HEADLESS_SERVER_URL` | — | Loopback base URL of the fake server, read by the headless guard in `bot.py` and by `eval/headless/bot_entry.py` to point the real Gemini SDK (`base_url`), Groq, Cloudflare, Pollinations and search clients at loopback fixtures. Must be an http(s) IPv4 loopback URL (`127.0.0.1` or `localhost`) with a valid port. |

`HEADLESS_KEEP_RUN_DIR` (read by the scenario runner, not the bot) keeps the temporary state directory after a run for inspection.

## Hugging Face Space identity

| Variable | Default | Purpose |
|---|---|---|
| `SPACE_ID` | set by Hugging Face | Platform-provided Space identifier. Its presence marks the runtime as production for the mandatory `ADMIN_SECRET_SEED` check. |
| `SPACE_HOST` | computed from the two below | Host used to register the Telegram webhook. Hugging Face usually sets this automatically. |
| `SPACE_AUTHOR_NAME` / `SPACE_REPO_NAME` | `silverelixir` / `lumen` | Used only if `SPACE_HOST` isn't set. |
