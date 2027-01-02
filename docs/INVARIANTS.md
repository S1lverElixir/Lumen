# Regression invariants

Current contracts that have caused real failures. They are grouped by area; the
tests protect the executable behavior, while this file explains what must stay
true when the surrounding code changes.

## State, storage and consent

- Chat state, quota counters, consent and the deletion queue use separate write
  guards. Honor `_state_load_failed`, `_chat_snapshot_unloaded` and
  `_quota_load_failed`; a failed read must not overwrite a durable copy.
- New deletion paths go through `_pending_chat_deletions`, drained by
  `_delete_chat_storage_limited`. Never call the unguarded `_delete_chat_storage`
  directly; it lacks retry, cancellation and index-tombstone handling.
- A snapshot that exists but cannot be read is preserved under
  `lumen:chat:<id>:corrupt` and the chat enters the missing-key repair path. A
  missing snapshot is not frozen; a frozen chat cannot accept new history.
- New chats enter the replacement barrier before the first snapshot: the journal
  is written before the snapshot, and the index is published only after the
  snapshot is durable. A chat whose remote key is missing is not frozen.
- Startup reads fan out in a bounded thread pool. Restored snapshots drop lone
  surrogates and reject malformed history, media and draw entries without
  discarding the rest of the snapshot.
- A failed flush deletes removed per-chat keys only after the snapshot has been
  read or startup loading has failed. A frozen chat is skipped by the periodic
  flush and is still counted in the index.
- Shutdown attempts one quota recovery before the final save. The final state
  flush and quota save run in a daemon thread with bounded waits; a dead
  background loop is logged and does not abort shutdown.
- `/settings` writes consent and quota state outside the chat lock, with its
  own quota write lock, so a busy answer cannot block a privacy switch. Chat
  state still uses `mark_state_dirty`.
- Consent is stored in the quota snapshot and mirrored in each chat snapshot.
  A later explicit opt-in wins over an older opt-out; a future-dated stamp is
  ignored. Unknown consent fails closed when chat state exists but the quota
  snapshot is missing.
- A parked consent migration (for example, a group upgrade during a quota
  outage) is kept in the durable store as well as in the local journal, so a
  restart cannot resume trace collection without consent.
- Quota recovery merges bans, annotations and counters additively and clears
  non-finite marks. Ban annotations stay within `MAX_BAN_META_ENTRIES`; banned
  user values remain bare timestamps for backup compatibility.
- A quota refund rolls the day first and validates the reservation token; an
  evicted or rolled-over snapshot cannot be refunded into a new reservation.
- The administrative export validator and backup workflow share the same strict
  snapshot contract. A partial or malformed snapshot is rejected before the last
  good backup is replaced.

## Telegram behavior and transport

- The Telegram contract has three states: delivered, definitely not delivered and
  unknown. A post-response decode failure is unknown: count it as delivered for
  duplicate protection, never resend it and never refund it. A definite non-delivery
  counts toward the relay breaker; an unknown outcome also counts there because the
  relay node failed.
- A `429` is the only definite non-delivery that gets an extra bounded attempt.
  Callers with configured retries keep their normal attempt count. Timeouts remain
  unknown. A `200` body with `ok: true` but no result is a malformed node answer,
  not a success.
- TikTok and TTS sends use payload-aware timeouts clipped to the remaining message
  budget. Check the budget immediately before a send and before starting a new
  network stage. Below the minimum remainder, abort instead of starting.
- An uncertain TikTok media upload is never resent or reported as delivered; the
  user is told to check the chat. `/stop` removes a frozen status bubble.
- Every multi-chunk send, TTS part, TikTok send and continuation bubble carries the
  forum thread id and business connection.
- Non-owner replies and user-facing errors never name a provider or model.
  `/stats` and `/selftest` are owner-only diagnostics and may name internals.
- Owner-only commands are dropped before handlers for non-owners. Forwarded copies
  never execute as owner commands.
- Ban identity checks the presented sender, forwarded origin and guest caller.
  Anonymous admins use the chat identity, never Telegram's shared fake user id.
- Only the answer author or the owner can stop an answer. Stop controls stay
  outside the chat lock so they can interrupt work.
- The status line never contains a provider name or model fragment. Internal
  prompt labels and scaffolding are trimmed before display and history writes.

## Streaming, status and formatting

- `turn_committed` means an early branch already wrote the turn and closed the
  visible response. A later failure must not edit bubbles or interruption flags.
- All finalizer edits take the shared per-chat edit gate with `force=True`.
  "Message is not modified" is a semantic success, not a transport failure.
- A stream extension is shared with the chunk generator, so the deadline between
  chunks matches the route deadline. Finish reasons such as length reach
  provenance, trace and continuation on both streaming and non-streaming paths.
- The "Thought for N seconds" header is added only when header and body fit the
  Telegram message limit. Drop the header at the boundary, never the answer.
- A catch-up frame is at most 60 characters. If the tail does not fit the frame
  budget, paint the whole tail in the final edit.
- Markdown rendering closes partial fences and inline code, preserves tables,
  placeholders and nested code, and never drops the tail of an answer.
- The Stop control rides the live bubble: a reply keyboard in private chats and an
  inline button in groups. A non-streamed fallback leaves no stop control.
- Cancellation cleanup still removes the Stop control and the per-chat edit gate;
  each cleanup await is guarded separately and cancellation is re-raised last.
- A closed status stage never reuses the live phrase. Every phase key exists in
  all 25 locale files.

## TTS, images and media

- A TTS call succeeds only after non-empty audio bytes exist. A `200` with an
  empty or padding-only body is an error and must not clear a previous cooldown.
- Paid Groq Whisper calls need a per-user STT reservation before the provider request.
  `DAILY_USER_STT_LIMIT` bounds attempts per day; a probe-blocked transcript still
  spends its attempt, and an exhausted STT share falls back to the Gemini audio route.
- Blank `/draw` and `/tts` use a separate anti-flood bucket; over the limit the
  request is dropped silently instead of sending another reply.
- A paid draw-description call is skipped when the user's draw or total limit is
  certainly exhausted. Explicit draw requests/commands refuse through the atomic
  reservation before any prompt rewrite; soft edit/visual branches skip the paid
  resolver and fall through to the normal text answer when no reference applies.
- The audio container is sniffed from bytes: MPEG frame header, ID3 tag, ADTS or
  Ogg/Opus. A guessed MP3 with no decoded output fails instead of sending silence.
- A rate limit anywhere in an exception chain keeps its verdict; a status-less
  leaf does not erase it.
- TikTok downloads have their own per-user daily count and byte limits plus a
  process-wide daily byte budget; bytes are reserved before download and charged
  for bytes actually read, including partial reads before a cap abort. Group
  TikTok links require an explicit mention by default (`TIKTOK_GROUP_REQUIRE_MENTION=1`).
- A voice reply does not re-raise a Telegram send failure. Delivered chunks stay
  charged; definite failures return their reservation; unknown outcomes stay
  charged and silent.
- Image generation accepts a rewritten prompt only after stripping a preamble,
  label or markdown decoration. The `NONE` sentinel is checked on the stripped
  body and is a refusal, not a prompt.
- Draw versions, undo history and context timestamps are part of the chat
  snapshot. Undo and redo resend by `file_id` without spending quota. A photo
  over Telegram's photo cap is delivered as a document.
- The "More variants" keyboard is cleared with an explicit empty keyboard object.
- Image moderation is terminal for that request because provider compute has
  already been consumed; provider outage or network failure pauses only that
  provider and continues the fallback chain.

## Search, routing and model identity

- External search is keyless: no Tavily, Brave, Exa or YouTube API key is read
  or called. Search caps are process-wide daily ceilings, and a failed or empty
  query spends a retry token before a real loop slot. Per user, planner calls and
  executed searches share `DAILY_USER_SEARCH_LIMIT`; the attempt is reserved before
  the provider or network call and is not refunded by `/stop`.
- `WEB_SEARCH_ENABLED` and `WEB_SEARCH_FACT_APIS` are on-switches: `0`, `false`,
  `no` and `off` disable them.
- External search layers run in parallel inside `WEB_SEARCH_TIMEOUT_SEC`. A single
  layer failure does not discard the other sources.
- Search trigger words respect script boundaries: Latin and Cyrillic match whole
  words; scripts with clitics or no spaces use the documented substring rules.
- A comparison with an explicit leading frame is split into at most three object
  queries. A bare conjunction is never split. `compare` as an ordinary verb is not
  a frame.
- A question about the bot's own model or version is suppressed from search in
  every possessive form; the answer is not sourced from the web.
- The agent search loop counts only executed searches, deduplicates queries and
  stops before a new step after `/stop` or an expired deadline. A planner that
  emits the bare `[[SEARCH]]` marker gets one counted direct fetch.
- A `[[SEARCH]]` request never reaches cooldown, exhaustion, quarantine or
  `model_failures` stats. The marker itself never reaches a status bubble, history
  or query arguments.
- Freshness responses carry today's date. The "no live search" prefix survives
  only when the kept answer was generated without evidence.
- Page reads use a guarded relay route: public HTTPS hosts only, no redirects,
  text only, bounded body and timeout. URLs must already appear in the user's
  message, current results or an already-read page.
- A page-read reservation is taken synchronously before the first await. Only a
  failure before the relay request refunds both shares; a failed request, empty
  page or cancellation after `session.get` counts as an attempt in both counters.
- A `/stop` during evidence collection or before a marker retry consumes the daily
  slot only when planner, search or page-read work already reached a provider. A
  stop before any provider call still refunds the reservation; a stream stopped after
  the provider request started consumes its bound slot.
- Choosing a model from a route respects measured speed and quota state, but the
  search-grounding boundary is never crossed on freshness routes. Transient
  `429`/`503` or an empty answer never removes a model permanently.
- Provider failover keeps a reserve slice of the route budget for the next
  provider, bounded to at most half the budget.
- The identity-leak filter catches exact model ids, first-person model/provider
  identifications and injected-payload echoes before history and display. The
  model-name registry is a deny list, not the routing order.
- Input injection checks are deterministic and do not call the model. Ordinary
  questions about Android developer mode, Python debugging, code and Minecraft
  are not treated as jailbreaks without explicit injection context.
- Answer polish is deterministic and idempotent: it trims decorative emoji,
  normalizes list markers and removes clearly foreign function words under strict
  thresholds without touching code, links, tables or technical terms.

## Logging, privacy and diagnostics

- Logs are publication. Never write user text, media bytes or secrets; use
  identifiers, hashes or counts. The secret registry in `lumen/config.py` drives
  redaction for logs, `/logs`, trace and Sentry.
- Public Space logs hash id-like fields, long numbers, links and IP literals.
  Metrics after `=` stay readable. A new secret environment variable needs a
  `_SECRET_NAMES` entry and a regression test.
- The trace store is opt-out in private chats and opt-in in groups; a group
  records nothing until an explicit enable. It keeps salted hashes and placeholders, not raw chat ids or
  handles; `t.me`/`telegram.me`/`telegram.dog` user, chat and invite links and
  `tg://resolve|join` links are folded too. Banned
  senders are not recorded by the inbound middleware. `/settings` stops new trace
  records for that chat; existing archived records are not rewritten.
- The trace tail is read from the end of the file, not loaded whole. A read
  failure triggers an index retry even when the index was not marked dirty.
- `/diag` reports capabilities without spending model quota or clearing
  exhaustion/cooldown marks.
- Sentry collection drops locals, source context, request headers, bodies,
  cookies, query strings and breadcrumbs. Error messages become the exception
  type plus a safe HTTP status; known secrets are scrubbed in raw, JSON-escaped
  and repr-escaped forms.
- Live admin endpoints (`/admin_keys`, `/export_state`, `/devtrace`,
  `/devtrace/export`, `/webhook_url`, `/diag`) are owner-only and are never called
  by agents or tests.
