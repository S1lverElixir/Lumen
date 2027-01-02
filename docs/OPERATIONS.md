# Operations

Deployment, proxy, diagnostics, backup and the manual checks that automated tests cannot cover. Runtime behavior is described in [ARCHITECTURE.md](ARCHITECTURE.md); configuration defaults are in [ENVIRONMENT.md](ENVIRONMENT.md).

## Deploy paths

Two production surfaces deploy independently, both gated on a green CI run of the same commit.

### Hugging Face Space

`sync-to-hf.yml` runs on `workflow_run` of CI for `main` only. It checks out exactly the SHA CI tested, refuses to move unless that commit descends from the Space's current `main` (a hotfix made directly on the Space fails the sync loudly instead of being overwritten), then pushes with `--force-with-lease`. A green CI run on `main` is a deploy.

`reconcile-hf.yml` is the manual exception for a Space whose `main` no longer shares commits with GitHub `main` (a rewritten history or direct Space commits): after the owner types the confirmation input, it replaces the Space `main` with the current GitHub `main` under the same concurrency group, with `--force-with-lease` on the SHA read through `ls-remote`. Normal deploys never take this path.

The Space builds the image from `Dockerfile` and runs `python -u bot.py`. On startup the bot registers its own webhook; if that fails, check the logs for `[webhook] setWebhook failed` and register manually:

```bash
curl -H "Authorization: Bearer <ADMIN_PANEL_KEY>" https://<space-host>/webhook_url
```

Fill the `register_url_template` it returns by hand, with curl — never open a token URL in a browser. `WEBHOOK_SECRET` and `ADMIN_PANEL_KEY` are derived from `ADMIN_SECRET_SEED`; `/admin_keys` returns them and takes `BOT_TOKEN` as its bearer.

### Deno proxy

`deploy-proxy.yml` runs on every green CI run on `main` and validates the workflow every time, and can also be dispatched by hand on `main` (a green CI run for that SHA is still required); both deploy steps are gated by the repository variable `DENO_PROXY_DEPLOY=1`. Until that variable is set, a run whose deploy steps are skipped never means the proxy was updated. The older diff-only condition was removed because GitHub runs CI once per push for the new tip only, and a proxy commit inside a multi-commit push never got a run of its own; deploying unchanged code is idempotent.

The OIDC exchange to Deno Deploy is currently broken (the CLI receives the sign-in page), and Deno Deploy has announced shutdown. The workflow passes the optional `DENO_DEPLOY_TOKEN` repository secret; an empty value keeps the OIDC path. While the relay is not re-shipped it keeps its previous revision, `/read` answers `401`, and page reading pauses itself; the bot logs `[read-page] relay <host> does not accept our proxy secret (HTTP 401)`.

Manual fallback, from a checkout of `main` whose root directory contains `proxy/proxy.ts` (that path is the app's entrypoint; using `proxy` itself as the bundle root fails with `REVISION_FAILED` while Deno keeps serving the previous revision):

```bash
DENO_DEPLOY_TOKEN=... deno deploy . --prod --org silverelixir --app lumen-proxy
DENO_DEPLOY_TOKEN=... deno deploy . --prod --org silverelixir --app lumen-proxy-backup
```

Both apps must end up with the same file. The Cloudflare Worker port in `worker/worker.ts` keeps the same contract and tests but needs a host the Space can reach; the Space cannot reach `*.workers.dev`.

## Proxy setup

Hugging Face egress is blocked by the Telegram Bot API and rejected by TikWM; `api.cloudflare.com` silently hangs. One pass-through proxy on Deno Deploy (`proxy/proxy.ts`) fixes all three:

```bash
TELEGRAM_API_BASE_URL=https://<proxy-domain>/fetch/api.telegram.org
TIKWM_API_BASE_URL=https://<proxy-domain>/fetch/www.tikwm.com
CLOUDFLARE_AI_BASE_URL=https://<proxy-domain>/fetch/api.cloudflare.com/client/v4/accounts
LUMEN_PROXY_SECRET=<random string of at least 32 printable ASCII characters>
```

- The secret is required on every proxy and on the bot when proxies are used. Use the same independently generated value on primary and fallback instances; random bytes encoded as hex are recommended. Without it the proxy returns `503` and the bot fails at startup for a configured proxy.
- The secret travels only in `X-Lumen-Proxy-Secret`, never in URLs or `Authorization`. The header is removed before the upstream request; Telegram bot-token paths and upstream `Authorization` stay unchanged.
- The proxy forwards only to an explicit host allowlist: `api.telegram.org`, `www.tikwm.com`, `tikwm.com`, and `api.cloudflare.com` restricted to `/client/v4/accounts/<id>/ai/run/...` and `/ai/models/...` because the image token rides in `Authorization`.
- Missing or wrong credentials return `401`; no valid server secret returns `503`; upstream failures return a generic `502`; redirects are rejected. The bot applies proxy auth to aiogram, raw Telegram and file requests, and TikWM metadata requests, including configured fallbacks.
- Deploy the updated bot client first, then the protected proxy: old clients cannot use the protected proxy. Proxy deployment is separate from the HF auto-deploy; shipping a proxy change is the owner's step.

Local serving requires `--allow-env=LUMEN_PROXY_SECRET` and network permission. `TELEGRAM_API_BASE_URL_FALLBACKS`, `TIKWM_API_BASE_URL_FALLBACKS` and `TELEGRAM_API_SMALL_BODY_HOSTS` are described in [ENVIRONMENT.md](ENVIRONMENT.md#telegram--tikwm-proxy).

## Diagnostics

`GET /` is the only unauthenticated endpoint: an in-memory readiness check for the container healthcheck. Every other endpoint requires `Authorization: Bearer <ADMIN_PANEL_KEY>`, except `/admin_keys`, which uses `BOT_TOKEN`, and `POST /webhook`, which Telegram authenticates with `X-Telegram-Bot-Api-Secret-Token`. FastAPI `/docs`, `/redoc` and `/openapi.json` are disabled, and every response carries `Cache-Control: no-store`.

| Endpoint | Purpose |
|---|---|
| `GET /diag` | Outbound reachability from inside the container (Telegram, Gemini, Groq, Munito, TikWM, Cloudflare AI, Pollinations). |
| `GET /webhook_url` | Computed webhook URL and a ready registration link. |
| `GET /export_state` | All chat histories and quota counters as JSON, for manual backup. |
| `GET /devtrace?n=200` | Tails the diagnostic trace as JSON. Consent rules are in [SECURITY_MODEL.md](SECURITY_MODEL.md#logging-and-error-tracking). |
| `GET /devtrace/export?since=<ts>&limit=20000` | Owner-only cursor export for the private archive; returns events newer than `since`, oldest first. The trace workflow calls it every six hours and stores the cursor in the backup repository. |

`/logs` (owner-only Telegram command) sends `bot.log` with secrets redacted. These endpoints expose keys or chat content, so they are never called from outside an authorized check.

## Backup and restore

Chat state and quota counters survive redeploys only when `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` are both set; otherwise they live on the container's ephemeral disk and reset on rebuild. `/export_state` produces a manual JSON backup. The scheduled backup workflow is owner plumbing, not an agent command: it runs daily at 03:00 UTC, refuses to commit into a non-private repository or a payload that fails the structural contract, and can alert through the optional `STATE_ALERT_*` secrets. `/export_state` answers 503 with `retry: true` while state is loading, after a failed load, while the snapshot is incomplete, or when validation fails.

The diagnostic trace is ephemeral for the same reason. `trace-backup.yml` exports it every six hours through `/devtrace/export`, appends NDJSON to `devtrace/YYYY-MM.jsonl` in the private backup repository and stores the last exported `ts` in `devtrace/cursor.txt`. It shares `SPACE_HOST`, `ADMIN_PANEL_KEY`, `STATE_BACKUP_REPO` and `STATE_BACKUP_TOKEN` with the state backup, refuses a non-private repository, and prints only counts and timestamps.

- **Records and retention.** Only schema v2 records are exported (v1 lines were written before handle folding). Records older than 14 days are filtered out of the working tree on every run (old month files are deleted and surviving files are trimmed by timestamp, including delayed cursor rows); git history still keeps their older revisions, so this limit is not a cryptographic purge.
- **Cursor safety.** A full page holds back its trailing same-timestamp group instead of splitting it, so the cursor never advances past unexported records that share the boundary timestamp. A group is returned whole when it is provably complete: the next record differs or none follows.
- **Cursor limit.** A single timestamp group larger than the page cannot drain with a scalar `ts` cursor, and neither can any tie group at a manual limit of 1. Writer stamps are unique, so this needs foreign duplicate stamps; drain such a group once by hand with a larger limit (up to the 20000 endpoint cap).
- **Consent.** `/settings` stops new records; it does not rewrite records already archived.
- **Malformed records** (invalid UTF-8, excessive nesting, non-canonical timestamps, non-finite or surrogate fields) are skipped rather than exported.
- **Future timestamps** are deferred until the wall clock passes them. The deferral is logged, but one longer than the retained trace volume can still rotate unexported records away. The writer's own timestamps stay monotonic across wall-clock steps and restarts in files it produced.
- **Wiped trace files with a stored cursor.** A cursor more than a day ahead of the wall clock is ignored automatically: retained records are re-exported, duplicates are possible. A cursor at most a day ahead filters the records written in that window permanently. The cursor-ahead warning in the bot log is the signal to reset such a cursor by hand.
- **Shared secrets.** If the state backup fails, the trace backup fails for the same secret drift; fix the two secrets first.

Raw trace files are never shipped in the Docker image or git.

To restore an `/export_state` file by hand: stop the bot, write every `chats[id]` to `chats/<id>.json` (or `lumen:chat:<id>`), rebuild `chat_index.json` (or `lumen:chat_index`) from those ids, write `global_quota` to `global_quota.json` (or `lumen:global_quota`), then start the bot and check `state.index_unreadable` and `state.consent_unknown` in `/diag`.

Local state files are per-chat JSON plus `chat_index.json` and `global_quota.json`; `chats/`, `devtrace*.jsonl*`, `export_state.json*` and their rotation files are excluded from the Docker image and from git. Restore with the storage protections intact: chat writers honor `_state_load_failed` and `_chat_snapshot_unloaded`, index writes honor `_state_load_failed`, quota writers honor `_quota_load_failed`, and deletion goes through the protected deletion queue.

A quota snapshot that is provably absent while chats exist leaves trace consent unknown: collection stays off for every chat and `/settings` cannot change it. The state is persisted as `consent_unknown` in `global_quota` and surfaces as `state.consent_unknown: true` in `/diag`. Restore `lumen:global_quota` from a backup or an `/export_state` file: loading a snapshot without the marker clears it, and the opt-out and ban maps stored in that snapshot become the live ones. A freshly written snapshot that is not a restore keeps the marker, so check `/diag` after a restore.

Restoring chats without `lumen:global_quota` keeps the opt-outs that each chat snapshot carries, so a chat that had opted out stays off after a restore. Chat snapshots written before this mirror existed have no such record: for them, restoring chats without the quota key does not fail closed once any quota snapshot exists, because its consent maps look like "nobody opted out" rather than "lost". Restore the quota key together with such chats, or delete the key before restoring so the startup check sees a missing snapshot. The fresh-start recovery does not write a snapshot by itself, so a restore made before any other quota write still fails closed. A restored opt-out from an older backup can lose to a later explicit "on" stamp, which is how the merge keeps a stale backup from overriding a newer choice.

Quota recovery is attempted once during startup, before the bot reports ready. If the retry succeeds — including the provably absent case, where the refusal is lifted and trace consent stays off — the first update is served normally. While storage is still unreachable, readiness is delayed by one request timeout (10 s), startup logs `[quota] Startup recovery did not complete`, and non-owner updates are refused until the retry window reopens (60 s).

## Secret rotation

- `LUMEN_PROXY_SECRET`: rotate on the Space and on both Deno apps together, then redeploy the bot before the protected proxy. `relay-deno.yml` copies the value from GitHub Secrets without printing it.
- `ADMIN_SECRET_SEED`: changing it rotates `WEBHOOK_SECRET` and `ADMIN_PANEL_KEY` without touching the Telegram token. Production refuses to start without it.
- A leaked secret is reported for rotation; never paste values into logs, reports or commits. The redaction registry is `_SECRET_NAMES` in `lumen/config.py`.

## Live smoke through the smoke bot

The private test group contains the production bot and a separate sender account, `@lumen_smoke_bot`. A live smoke run sends synthetic questions as the smoke bot into that group, records Lumen's answers and checks them with the offline review script. It never starts the bot locally and never touches production users.

- Secrets: `TEST_BOT_TOKEN` (the smoke bot token, no admin rights) and `TEST_BOT_TARGET` (the test group chat id or invite link) live only in the repository root `.env` or the process environment. Never print, paste or commit them; the scripts read them directly.
- Group requirements: both bots are members; the smoke bot can receive Lumen's replies (privacy mode disabled or admin rights in the test group). The production bot username `@LumenAI_bot` is refused as a target.
- The smoke proves the code that is currently deployed in the Space. After local changes, push and wait for the Space rebuild before running it; otherwise it tests the previous revision.
- Questions must address Lumen (the script adds the `Люмен, ` wake prefix when missing). Keep test questions synthetic and non-personal.

Run from the repository root so `.env` is found (or export the two variables):

```powershell
python eval/smoke_bot_suite.py --questions eval/smoke_questions.json
python eval/smoke_review.py
```

The suite script prints only progress counters, saves answers to `%TEMP%\lumen_smoke_suite.json` (override with `--out`), and `eval/smoke_review.py` flags empty answers, provider-name leaks, missing sources on fresh questions, missing comparison objects, missing official pages and emoji. For streaming-frame timing and edit intervals, use `eval/live_smoke_probe.py` with the same `TEST_BOT_TOKEN` and `TEST_BOT_TARGET`; it writes `%TEMP%\live_smoke_probe.json`.

## Manual smoke test

The offline full-path run is one command:

```powershell
python eval/headless/runner.py --all
```

It starts the real bot subprocess against a loopback fake Telegram Bot API, fake provider endpoints and a fake `/read` relay for every bundled scenario. No real token, Docker, VM or external network is used; the bot refuses non-loopback URLs in this mode. The run exits non-zero if any scenario fails and prints a final summary with every failed scenario and its `error.txt`. Per-scenario artifacts (`transcript.md`, `transcript.json`, `trace.json`, `state.json`, `bot.log`, and `error.txt` on failure) are written under `%TEMP%/lumen-headless/<pid>/` by default; `--out` chooses another root and `HEADLESS_KEEP_RUN_DIR=1` keeps the temporary state directory. A failed step reports its number and action, for example `step 2 (action='wait_for'): ...`.

The fakes follow the official wire schemas where the bot observes them: Telegram Bot API messages, `callback_query`, `guest_message`/`answerGuestQuery`, `getFile` and 429 `parameters.retry_after`; OpenAI-compatible Chat Completions chunks with `stream_options.include_usage`, `tool_calls` and `[DONE]`; Gemini REST `alt=sse`, `usageMetadata` and HTTP status names; Groq transcription JSON; Cloudflare Workers AI image JSON; and the Deno relay `/read` contract. Passing this run proves the local code path and its error handling, not a live service: it cannot prove Telegram's real client rendering, provider output quality, account quotas, real relay egress or real TikTok media.

Mapping of the former manual checklist to the offline run:

| # | Manual check | Offline coverage | Still manual |
|---|---|---|---|
| 1 | Short plain text via Munito and Gemini | Replaced: `plain_stream` (Munito) and `gemini_stream` (`MUNITO_ENABLED=0`). | Real provider wording/quality only. |
| 2 | Long message past `TG_MAX_LEN` splits | Replaced: `long_message_split` checks both ends and multiple active messages. | Real Telegram rendering only. |
| 3 | First stream model unavailable / total failure | Partly: `failover_gemini`, `provider_hang_failover`, `stream_interrupted_continue`, `provider_total_failure`. | Visual glitch-free handoff on a real client. |
| 4 | Munito `503 no free capacity` / empty key -> Gemini | Partly: `failover_gemini` (503) and `gemini_stream` (Munito off); empty key is also covered by provider unit tests. | Real provider outage and credentials. |
| 5 | Image without live need / multi-photo album | Partly: `photo_vision`, `photo_album` check download, image parts and answer path. | Whether a live vision model understands the photo. |
| 6 | Fresh question snippets and today's date | Partly: `search_fresh_answer`, `agent_tools_read_page` check snippets/page text reach the prompt. | The model honestly carrying today's date is live-model behavior. |
| 7 | Group mention bubble, checked step, smooth typing | Partly: `stop_callback_group` routes a mentioned group message and callbacks; `agent_tools_read_page` checks the search stage log path. | Stage bubble appearance and edit smoothness on a device. |
| 8 | Agent loop logs and toggles | Partly: `agent_tools_read_page` asserts `[router]` with `effort=medium` and `[agent]`; `plain_stream` asserts `effort=auto-off` and no `[agent]`. | Answer parity under `AGENT_TURN_ENABLED=0` / `EFFORT_AUTO=0` with a live model. |
| 9 | Site and YouTube links, Gemini daily limit refusal | Replaced for routing/refusal: `links_gemini_quota` (two Gemini answers, then refusal without a call). | Live URL-context quality and real Google quota. |
| 10 | Voice note Whisper / Gemini fallback | Replaced for pipeline: `voice_transcription`, `voice_fallback_gemini`. | Live transcription accuracy. |
| 11 | Media under a flaky relay | Not replaced: headless talks to the fake Bot API directly and does not run the Deno relay, health breaker or truncated/non-HTTP relay responses. Relay and transport tests cover their pieces; this live smoke stays manual. | Yes: flaky proxy/relay behavior. |
| 12 | TTS playback/duration and forced failure refund | Partly: `tts_failure_refund` checks the failure notice and returned TTS quota reserve. | Successful audio synthesis, duration and mobile playback (the stub has no real audio). |
| 13 | Draw refusal (`NONE`) and normal description | Replaced for the `NONE` resolver and quota/no-image path: `draw_refusal_no_image`; normal draw: `draw_cloudflare`. | Live image prompt quality. |
| 14 | Continuation bubble send failure keeps its note | Not replaced: needs a bubble-send failure injected on a continuation plus visual checks that it is not repainted or offered again; this manual check stays. | Yes. |
| 15 | Stream cut mid-answer, continuation, no-search note | Partly: `stream_interrupted_continue` covers automatic continuation and the painted head message. | Placement of a separate no-live-search note and real-client appearance. |
| 16 | Search after sources attached, retry keeps prefix | Not replaced: the hybrid path with a failed retry after evidence injection is covered by unit/search tests, not by this end-to-end run; keep the live check. | Yes. |
| 17 | Guest message inline answer | Replaced: `guest_inline_answer` checks one `answerGuestQuery`, no chat message and no status bubble. | Real Telegram guest client only. |
| 18 | TikTok watermark/fallback and `Draw a table` | Partly: `draw_refusal_no_image` covers `Draw a table` staying text. TikTok is not replaced: there is no TikWM/TikTok media fake in the headless server, so the live media smoke stays manual. | Yes: TikTok download and media checks. |
| 19 | Stop controls (group inline, DM square, `/stop`) | Partly: `stop_mid_stream` (`/stop`), `stop_callback_group` (group button, other user ignored, control removed), `stop_icon_dm` (DM square). | Tapping the continuation control to resume and device-level keyboard removal appearance. |
| 20 | Page reading: top page, invented URL, relay 401 | Replaced: `agent_tools_read_page` (page text reaches prompt), `read_page_invented_url` (invented URL never fetched), `read_page_relay_401` (30-minute pause and snippet-only answer). | Real relay network/HTML variety on live pages. |

What remains manual after the offline run:

- Live Telegram client: real streaming smoothness and typing pace, stage/status bubble appearance, keyboard removal after stop, tapping the continuation control after stop, and TTS audio playback/duration on mobile.
- Real services and model behavior: answer honesty (including today's date), vision/transcription/image quality, URL-context answers, real Google/Munito quotas, and live credentials.
- Flaky Deno relay: photo through a relay that returns a non-HTTP answer or truncated body (exactly one photo, charge not refunded, breaker counts the node), and a plain HTTP 502 page still delivered through the backup address.
- Continuation bubble failure: a long answer whose continuation bubble cannot be sent keeps the "could not send the rest" note, is not repainted as truncated, and is not offered a continuation.
- Search requested after sources are attached: no false "no search available" note in retry or final answer; a failed retry keeps the honest prefix on the first answer.
- TikTok: a link without a clean candidate may fall back to a watermarked file; a music-only page gets the honest refusal.

Routing changes additionally need two owner-side live checks: `/selftest` (Munito probe line, plus Gemini with the `gemini` argument) and `/stats` (Munito section only while active); `/diag`'s `munito_api` row is the quick egress check. These are not replaced by the headless run: they check real credentials and outbound reachability from the Space, which a loopback fake cannot prove.
