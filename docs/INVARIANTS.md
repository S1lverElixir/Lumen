# Regression invariants

Contracts that reviews found the hard way. Each one must not regress; tests pin most of them. Dates in parentheses mark the review that found the failure, not the only time it mattered.

## Chat state, locks and quotas

- Chat memory is inserted into a system message on every OpenAI-compatible loop attempt (non-streaming Munito), not only in the builder.
- The quota snapshot loads before the replacement journal is recovered: the load replaces the consent maps wholesale, so the other order drops a journaled opt-out for the lifetime of the process. An opt-out evicted from the capped consent map still fails closed from the chat snapshot mirror.
- A snapshot write removes its unique `.tmp` file on any failure, and a real `fsync` failure aborts the write instead of renaming a possibly empty file into place; only a filesystem that cannot fsync is tolerated.
- Restored chat and quota snapshots drop lone surrogates: one such string makes every later strict UTF-8 flush fail, so the restore boundary is the last place to remove it.
- A quota outage refuses every non-owner at the core entry, including passive group background and the TikTok download branch, because the ban list lives in the quota snapshot and those branches skip the daily reservation.
- Shutdown attempts one quota recovery before the final save, bypassing the retry throttle; otherwise mutations made during an outage (a new ban, an opt-out) are discarded even though storage has recovered.
- Sorting by measured speed does not cross the search-grounding boundary on freshness routes; ordinary routes are sorted fully, and the slow head is dropped.
- An HTTP 400 without signs of an invalid model (`invalid model`, `not a valid model`, `does not exist`, `model_not_found`, `unknown model`, `no such model`) does not trigger a global cooldown: it is an error in a single request.
- A state flush does not delete removed per-chat keys until the snapshot has been read or startup loading has failed, including the shutdown path. A load failure itself triggers an index retry even when the index is not marked dirty.
- A restored history entry without a media key (the shape the log writes) is kept as it was: the whitespace of a stored message is not stripped on every restore, and a legacy entry with a broken media list is still repaired.
- A chat whose snapshot was not restored (a failed read at startup) stays in the chat index: the freeze protects the remote copy, and the index entry is what makes that copy discoverable again. The replacement barrier is not used for such a chat — it hides the id from the index until a new snapshot is durable, and a frozen chat never gets one, so the history was lost after the next restart. A chat whose remote key does not exist at all is not such a case: there is no history to keep, and it takes the barrier like before.
- A new chat enters the replacement barrier before its first snapshot: the journal precedes the write and the index is published only after the snapshot is durable. If index-outage recovery proves that an outage-created id already has a remote snapshot, it removes only the replacement barrier and keeps the snapshot frozen rather than dropping that chat from the index.
- Quota recovery merges bans and their `ban_meta` annotations (they are not tied to a day), sums counters, covers every provider in the quota family, and clears non-finite marks from the snapshot on load.
- Ban annotations on load and write:
  - Loading prunes annotations whose ban did not survive sanitizing, and a snapshot without `ban_meta` clears live annotations like any other missing bucket.
  - `banned_users` values stay bare timestamps so backup validation and downgrade reads keep working.
  - The writer and the recovery merge hold annotations at the same `MAX_BAN_META_ENTRIES` cap the validator enforces, so a ban at the cap stores without its annotation and the owner reply then omits the reason.
  - Load cleaning also drops lone-surrogate code points from annotations, which would otherwise fail the strict UTF-8 encode of every quota flush.
- Accepted limits:
  - Downgrading to a build without `ban_meta` keeps the bans but silently loses the annotations on the next write.
  - `@username` resolution trusts loaded sender and ban-meta snapshots without freshness marks, so a single stale hit on a recycled username can ban its former holder (multiple hits refuse as ambiguous; the confirmation echoes the resolved ID snapshot for the owner to sanity-check).
- During `_quota_load_failed`, `/unban`, `/banlist` and reason updates on a ban that is visible locally are refused with an honest storage reply instead of being silently resurrected by the union-only recovery merge (usage and ambiguous parse errors still answer first). Brand-new bans still merge back, but a ban the failed load cannot see can take a new reason that recovery then drops (the ban itself survives), because the merge cannot tell a new ban from an invisible one.
- Author identity for bans:
  - The ban gate and reply-target resolution identify a message sent on behalf of a chat (`sender_chat`: a channel post, an anonymous admin, a forward from such a chat) as that chat, never by Telegram's shared fake `from_user`: that fake id is the same in every chat, so banning it would silence every anonymous admin everywhere.
  - The gate (`_moderation_author_ids`) checks the presented sender, a forward's original author, and a guest bot's caller, so neither a banned forwarder of an innocent message nor an innocent forwarder of a banned author's text gets through. Reply-target resolution keeps the single content author, and owner rights stay with `from_user`.
  - `/stop` is the exception only for the forward origin: it gates on the presented sender and a guest bot's caller (the stream owner is recorded by `from_user`, and the authorization uses it), so gating on the forward origin would take the emergency stop from an innocent forwarder.
  - Owner replies outside a DM never echo the `@username`/name snapshot (it may come from another chat and the whole group sees the reply); `/banlist` stays DM-only.
- Owner-only commands (`/logs`, `/stats`, `/selftest`, `/ban`, `/unban`, `/banlist`) typed by a non-owner are dropped before any handler, model turn, passive record, trace record or chat-state creation; the deny replies (and their strings) are gone on purpose, because confirming the command exists is itself the leak. A forwarded copy of an owner command never runs whoever forwards it, and an owner-command head addressed to a different bot is dropped in the fallback and on the guest path instead of becoming a model turn. `/ban`/`/unban` still run for the owner in groups; `/banlist` and the other diagnostics stay DM-only for the owner too.
- A per-user refund validates the persisted daily entry before decrementing the reservation token, so an evicted or rolled-over snapshot cannot be refunded into a reservation that no longer exists.
- Per-user charging settles the quota day before it looks at the reservation, and quota recovery merges counters once per recovery flip; the merge is additive, so a second merge of current counters would double them.
- `/stats` counters live in the same daily bucket as the quota and settle the day again with `force=True` (the reset acts only when the calendar day actually changed). The test suite keeps bucket isolation with an autouse fixture.
- `/tts` falls back on cancellation during synthesis, on the status bubble, on status deletion and in the send loop, and the `Exception` branch returns before any `await`.

## Streaming, status and transport

- `turn_committed` means an early branch has already written the turn to history and closed what the user sees. A failure after that point must not touch bubbles or interruption flags again.
- An edit answered with "message is not modified" is a semantic success, not a transport failure. `None` returned after `_tg_call`'s internal retries remains a failure streak.
- The tri-state Telegram contract is preserved end to end: a post-response decode failure is an unknown outcome, counted as delivered for duplication purposes, never re-sent, never refunded. A definite non-delivery counts toward the proxy breaker; an unknown outcome does not.
- A `429` (`TelegramRetryAfter`) is the only definite non-delivery that gets an extra attempt: a caller with `retries=0` (TikTok sends, the profile reads/writes and the stop-control send) receives one bounded wait and attempt, capped by `TELEGRAM_FLOOD_SLEEP_MAX_SEC` and by the remaining message budget; both the wait and the retry's timeout are clipped to that budget, and when 0.05 s or less remains the attempt is skipped and the definite 429 is returned as a non-delivery. A caller with configured retries keeps its N+1 attempts, spaced by `retry_after`. Client errors are definite non-delivery too, and timeouts stay unknown; both keep their existing rules without the extra attempt.
- TikTok media sends (slideshow, single video, audio) use a payload-derived timeout (base + about 1 s/MiB, capped at 180 s) clipped exactly to the remaining message budget, checked immediately before each upload; below a 0.05 s remainder the send is aborted instead of started. The same value is passed to aiogram as the per-request `request_timeout`, because the session's fixed 30 s total otherwise cuts a slow upload and reports it as unknown. An upload that still ends unknown is never re-sent, never counted as delivered, and answers the dedicated `tiktok_delivery_unconfirmed` text; `/stop` removes the status bubble instead of leaving it frozen.
- TikTok resolution, TikWM metadata, downloads and sends are stage-gated and bounded by the remaining message budget: after `/stop` or an expired deadline no new network work starts. A bounded stage is floored at 0.05 s so a nearly finished request can complete. The MP3 tagging start is gated, but the worker is a thread and is never cancelled after it starts: the temporary directory outlives it, its exception is awaited, and cleanup runs only afterwards. The ffprobe/ffmpeg calls are bounded per subprocess. Accepted error-channel network work: the initial status bubble before the first gate (it carries the deadline error) and the `tiktok_delivery_unconfirmed` reply after an upload timeout (it is the only way to warn about a possibly delivered file).
- Every field a classifier reads (`original`, `retry_after`, `__cause__`, `str()`) goes through a suppressing helper; an exception inside the `except` block of `_tg_call` would drop the call out of the contract.
- A non-HTTP answer from a relay is recognized by `HttpProcessingError` in `__cause__`, not by a status number in the text, so an honest `502` stays retryable for failover.
- Stop-control and keyboard cleanup normalize the unknown sentinel instead of calling message methods on it.
- A closed status stage never reuses the live phrase; past-tense keys exist for every phase in all 25 language packs.
- The Stop control stays enabled in production and outside the chat lock; a non-streamed fallback leaves no control because that path cannot honor the flag. The stop square rides the live status/placeholder bubble (no separate control bubble): a reply keyboard in DMs, an inline button in groups so it arrives despite privacy mode. Retries and the search pass keep it across the reused bubble; the DM keyboard is cleared by turn-ending cleanup under the chat lock (stream finally, non-streaming fallback and outer finally — never from the out-of-lock press handler, which would race the next turn), with no in-memory chat flags, and the click message is deleted only after an accepted stop. Anonymous/fake senders and unknown stored owners are denied.
- The deadline the stream loop extends is shared with the chunk generator (a box), so the extension reaches the wait between chunks; capturing the original float cut every live answer at the route budget.
- The provider finish reason reaches provenance on the streaming path too: a reply cut by the output cap is marked truncated, traced as truncated and continued once, exactly like the non-streaming path.
- The collapsed "Thought for N s" header is added to the first bubble only when header and body fit Telegram's 4096 limit. A chunk that already fills the limit was rejected with 400 and the tail of the first chunk was lost with it; at the boundary the header is dropped, the answer never is.
- The status line carries no provider fragment: a bare version after a removed model name ("DeepSeek V4.1") is consumed with the name, because the line is visible to every member of a group.
- Multi-chunk text, TTS parts, TikTok media and streaming continuation bubbles carry the forum thread id and business connection that `Message.reply` would copy; a bare `chat_id` send lands in the forum's General topic.

## TTS and media

- A TTS call counts as success only once audio bytes exist. A `200` with an empty or padding-only payload is an error: it would deliver a silent voice note and clear a previous `429` cooldown.
- The TTS container is sniffed from bytes: MPEG frame header with real version and layer bits, an `ID3` prefix as a tag rather than proof of playability, ADTS recognized as AAC. When ffmpeg produced no output for something guessed to be MP3, the call fails instead of sending an undecodable note. Known limit: a PCM stream that ffmpeg wraps into a noisy-but-valid OGG still ships.
- TTS keeps one `ERROR` log record per model per call, and the logging path itself never raises.
- A rate limit found higher in an exception chain survives the walk to the end; a status-less leaf must not erase the verdict.
- A voice reply does not re-raise a Telegram send failure. `None` from `_tg_call` is a definite failure: one notice, undelivered chunks return to the daily reserve, delivered chunks stay charged. An unknown outcome stays charged and silent.
- A photo-post slideshow with no downloaded slides refuses unless `play` is a video file; a video post with `play=.mp4` still goes through the normal video branch.
- `eval/live_smoke_probe.py` requires `TEST_BOT_TARGET` and refuses a production address.

## Drawing

- A description is accepted as a prompt only after its preamble is stripped: a label (`Prompt:` / `Описание:`), an acknowledgement (`Sure, here is the prompt: NONE`) or markdown decoration is a refusal, not content. The sentinel check runs on the stripped body.
- For the NONE sentinel, label cutting trusts only a strong separator (`:`, `;`, `…`, `—`, `–`, `!`, `?`), never a comma or a full stop; ordinary preamble stripping may also cut at a comma or a period followed by a space: `NONE, but a cinematic shot of …` is a refusal followed by real content.
- Markup stripping keeps a minus that precedes a digit: `-35mm` and `f/1.8 - 1/60` are prompt content, not list bullets.
- Draw versions and undo history are part of the chat snapshot; a redeploy must not delete them while the pictures stay in the chat.
- The «Ещё вариант» keyboard is cleared with an explicit empty keyboard object, because aiogram drops falsy fields.

## Search and quotas

- Keyed search (Tavily in production): basic search costs one credit; the free plan is 1,000/month, so the shared caps are 30/day and 900/month, with a per-person cap on top (`SEARCH_API_USER_DAILY_LIMIT`, default 10). The owner bypasses the personal cap but not the shared day or month. A credit is charged only for a successful request; the actor is set in the chat-lock context.
- A question about the bot's own model or version is suppressed in every possessive form, including the instrumental ("в твоей модели", "в вашей модели"): the answer is not from the web, and the search would push the model toward naming a provider.
- An empty search result spends one of two retry tokens, not a real search slot; after both tokens are gone the slot is charged. A comparison with an explicit frame is split into one query per object (at most three), and the evidence phase adds a missing object itself. The English conjunctions (`and`, `or`) split a framed comparison too: `compare` is an English frame, and without them the second object was answered from memory. They split only when the frame LEADS the question: in "how do I compare rent and rates" the `compare` is an ordinary verb, and its `and` must not become two search queries.
- A site-scoped manufacturer query keeps the product line: the query names `iPhone 15 Pro` on `apple.com`, not the brand `Apple` — the brand is the domain, the product word is the query.
- `WEB_SEARCH_ENABLED` and `WEB_SEARCH_FACT_APIS` are on-switches: `0`/`false`/`no`/`off` disable them, like every other switch. A literal `1` test silently disabled the whole search layer for an operator who wrote `true`.
- The Google News freshness filter follows the news intent: a term-table trigger (`сегодня`) gets `when:1d` as well, so a "today" question is not answered from a 90-day-old article.
- The agent loop's evidence block is wider (8 rows / 3,600 chars) than the default (5 / 2,000). One automatic page read is allowed only with thin evidence, at least 12 seconds left and a free personal read slot.
- The diagnostic trace stores salted id hashes and placeholders instead of usernames; `read_since` is owner-only and the archive lives in a private repository.
- The identity-leak filter covers natural self-identifications ("as an AI model developed by X", "X built me", "the model behind me is X"), Greek and script-g homoglyphs and the vendors in the model catalog; an exact internal id is a leak even inside `model:<id>` or before `:free`.
- The input prefilter folds typographic punctuation, strips the same invisible set as the output detector, and catches show/tell/reveal/disclose-your-system-prompt forms; the developer/debug-mode words still require explicit jailbreak context so Android and Minecraft questions reach the model.
- Once the keyed layer is exhausted, the same turn falls through to the free layers: the person gets search, not silence.
- A `[[SEARCH]]` request never reaches rate-limit marks, unavailable marks, quota marks, the empty-answer quarantine counter or the `model_failures` stat.
- A planner answering with the bare marker instead of a tool call gets one counted direct fetch (Munito and Gemini planners alike) and no re-plan; the in-loop fallback fetch is suppressed for that turn, while the separate post-hoc freshness retry may still fetch once by the person's wording. The marker never reaches a status bubble, the transcript or query arguments.
- The "no live search" prefix survives exactly when the kept answer was generated without evidence: the kept-evidence flag is set on a successful generation pass (first, marker-retry, post-hoc retry) when that pass had sources injected or was grounded in live search, and the canned fallback text clears it. Snippets already injected in the prompt therefore count as evidence once an answer is generated from that prompt. Auto-continuation does not change it, and its note goes out as a separate message, never by editing the already-painted head bubble.
- Page-reading attempt and per-person shares are reserved synchronously before the first await; failure or cancellation refunds the personal share while the global attempt continues to protect relay traffic.

## Logging

- The logging queue is process-wide and intentionally unbounded: `bot._LOG_QUEUE_HANDLER` is reused by every `_setup_logging`, `QueueListener.stop()` has no timeout, and a stalled writer thread costs shutdown time instead of dropping records. The exit cost is accepted, not fixed.
- The stop filter is cleared at startup, and a formatter failure names its exception type, so neither a restarted logger nor a broken format line fails silently.
- Logs carry identifiers or hashes, never user text, media bytes or secrets; a long numeric chat or user id is hashed in public Space logs.
- Public id hashing is keyed by the admin seed and covers named id fields (`*_id`, `id`, `by`, chat/user/update aliases) at any length, generic `key=value`/`key:value` numbers (including compact JSON) outside a small metric allowlist, bare numbers from 5 digits (including `t.me/c/<id>` links and `@<id>` mentions), IPv4 and valid IPv6 literals. Metrics after `=` (bytes, tokens, durations) stay readable, so a 6-digit byte count is no longer mistaken for an id.
- Every line carries the chat, user and update context when the path sets it; `_LOG_UPDATE` is set from an integer `update_id` around task creation, so two simultaneous turns in one chat are distinguishable.
- `LOG_LEVEL` above `ERROR` prints a stderr warning because it also silences Sentry; aiogram is pinned to `INFO`, so `DEBUG` cannot dump the full `Update` repr with message text.
- Successful `/admin_keys`, `/webhook_url`, `/export_state`, `/devtrace`, `/devtrace/export`, `/settings` consent changes and `/reset` leave one metadata-only, bounded single-line audit line; `/ban` logs only a real state change. Rejected webhook bodies, non-object updates and detached task failures are logged by type, and a skipped quota refund names its reason (WARNING for `entry_missing`, DEBUG for the expected rollover/unused paths).

## Deploy

- The Hugging Face sync checks out exactly the SHA CI tested and refuses to move unless that commit descends from the Space's current `main`.
- The `/diag` storage probe authenticates with the Upstash token: the REST API answers 401 without it, and the storage backend showed red while it was perfectly healthy.
- Deno proxy deploy steps stay gated by `DENO_PROXY_DEPLOY=1`; a skipped run never means the proxy was updated.
- Shipping a proxy change and rotating `LUMEN_PROXY_SECRET` are owner steps; the bot client is deployed before the protected proxy.
