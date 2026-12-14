# TikTok Audit — Independent Cross-Check (2026-12-12)

Read-only adversarial cross-check of `docs/archive/TIKTOK_AUDIT_2026-12-12.md`. No product code,
tests, config or protected files were modified. The only repository artifact is this report.
Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`, no commits).
Runtime: `C:/Dev/lumen/.venv/Scripts/python.exe`. No live network, no `.env` read, bot not started.

## 1. Method and independent inventory delta

### 1.1 Method

1. Fresh repository-wide searches (not the audit's notes) for `tiktok`, `tikwm`, `tt2dsp`,
   `hdplay`, `wmplay`, `live_images`, `music_info`, `itunes`; every hit was traced to callers.
2. Full reads of `lumen/tiktok.py`, `lumen/tiktok_flow.py`, `lumen/transport_calls.py`,
   `lumen/telegram_transport.py`, the TikTok paths of `lumen/message_core.py`,
   `lumen/message_parse.py`, `lumen/status.py`, `lumen/rich.py`, `lumen/admin.py`,
   `lumen/commands.py`, `proxy/*`, `worker/*`, the relevant docs and tests.
3. Falsification pass per finding F1–F12 against the cited lines, then a second fresh pass.
4. Executable checks with three harnesses kept **outside the repository** (system temp), reusing
   the suite's fakes; `.env` was hidden and env stubs applied exactly as `tests/conftest.py` does.
   No mock re-implements product logic except payload fakes; the real functions under test run.
5. Baseline re-run: `pytest tests/test_bot_tiktok.py -q` → **185 passed**, 3.14 s; `pyflakes` on
   the TikTok modules → **rc=0**.

### 1.2 Inventory delta (not in the audit's table)

| Path | TikTok relevance | Audited |
|---|---|---|
| `lumen/limits.py` | `TELEGRAM_MEDIA_TIMEOUT` (25 s) used by every TikTok send; `_env_number` for TikTok limits | Yes (finding N2) |
| `lumen/config.py` | `LUMEN_PROXY_SECRET` registration/redaction for the TikWM proxy header | Yes |
| `lumen/app_context.py` | `APP.bot`, `APP.http_session` used by TikTok and the shared session | Yes |
| `lumen/errors.py` | `_error_status` / `_exc_struct_status` used by `_tg_call` classification | Yes |
| `lumen/log_context.py`, `lumen/typing_pace.py`, `lumen/formatting.py` | Chat marker, status edit budget, status rendering | Yes (tangential) |
| `lumen/system_prompt.py` | Unconditional "without watermarks" feature claim | Yes (N5) |
| `worker/worker.test.ts` | Workers relay allowlist/redirect tests for TikWM | Yes |
| `.github/workflows/deploy-proxy.yml`, `relay-deno.yml` | Proxy/relay deploy path | Not reviewed (owner plumbing) |
| `tests/test_bot_admin.py` | `/diag` TikWM probe coverage | Yes |
| `tests/test_audit_fixes_30_11.py`, `tests/test_audit_fixes_r24b.py` | `TelegramRetryAfter` transport-classification tests (relevant to F2) | Yes |

No TikTok function in the two core modules was missed. The audit's inventory is otherwise complete.

### 1.3 Executable checks (outputs quoted verbatim or abbreviated)

| Check | Result |
|---|---|
| F1, audit repro 6×30 MB slides / 200 MB post / 75 MB per-file (scale-equivalent, 1 unit = 1 MB, 5 ms fake download) | `delivered=5 max_concurrent=2`, caps `[15, 50, 65, 75]` — **reproduced** |
| F1, starvation `[75, 75, 60]` / 200 / 75 | `delivered=2`, caps `[50, 75]` — third slide aborted at cap 50 < 60 |
| F1 control `[20]×5` / 200 / 75 | `delivered=5`, no cap below 20 |
| F6, 11 slides with the **real** media slot | `max_concurrent=2` (slide semaphore 8 not reached) |
| F12, one 60-unit video slide, 75 download cap, 50 video cap | download `cap=75`, slide skipped at 50 |
| F2, `_tg_call` raising `TelegramRetryAfter(..., retry_after=7)`, `retries=0` | `result=None`, `elapsed=0.001`, no wait |
| F2 control, same exception with `retries=1` | retried once, succeeded |
| F3, `_download_url_bin` → `None`, declared size 0 | `TikTokUserFacingError: ... gave neither video nor photos ... may be deleted ...` |
| F4, canonical `https://www.tiktok.com/@u/video/123` | resolver called **1** time; matcher returns True |
| F7, valid hydration with no `tt2dsp` | **2** TikTok page fetches |
| F8, `TelegramEntityTooLarge` through `_tg_call` | returns `None` (branch unreachable in `handle_tiktok`) |
| F9, `lumen.tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = 10` | orchestration cap still `78643200` (75 MB) |
| F11, scheme-less / `http://` TikWM base | `ValueError: Proxy base URL must use HTTPS ...`; shared session creation fails |
| Localization, 14 `tiktok_*` keys × 25 languages | no missing key |
| F10, `TIKTOK_GROUP_REQUIRE_MENTION=1` | group TikTok → passive-only `True` (comment says otherwise) |
| N1, `_MSG_DEADLINE` already expired | resolution + metadata + one download still performed; no abort |
| N2, send method slower than `call_timeout` | `_TG_UNKNOWN`; slideshow returned `True`, no error |
| N4, DSP page 404 | global cooldown 300 s; next unrelated track made **0** requests |

Limits: no live TikTok/TikWM/Telegram calls, so real throughput, the photo-post DSP URL and
flood behavior remain owner-only checks. Byte sizes for budget tests were scaled; all comparisons
are linear thresholds, and the `[75,75,60]` case is the deterministic form of the defect.

## 2. Per-finding verdicts F1–F12

**Counts: 12 CONFIRMED, 0 REJECTED, 0 INCONCLUSIVE.**

| ID | Verdict | Audit severity | Cross-check severity | Note |
|---|---|---|---|---|
| F1 | CONFIRMED | Medium | Medium | Repro holds; "silent" is overstated and the proposed fix is insufficient |
| F2 | CONFIRMED | Medium | Medium | 429 with `retries=0` is a definite `None`, never waits |
| F3 | CONFIRMED | Medium | Medium (Low–Medium defensible) | Exact misleading text reproduced |
| F4 | CONFIRMED | Medium | **Low** | One needless request; 18 s only on degraded egress |
| F5 | CONFIRMED | Low | Low | Music ffmpeg/ffprobe bypass the probe cap |
| F6 | CONFIRMED | Low | Low | Real parallelism measured at 2; docs say 8 |
| F7 | CONFIRMED | Low | Low | Two DSP fetches; no DSP/iTunes throttle |
| F8 | CONFIRMED | Low | Low | `TelegramEntityTooLarge` vanishes in `_tg_call` |
| F9 | CONFIRMED | Low | Low | Value-copy import bypasses the canonical patch seam |
| F10 | CONFIRMED | Low | Low | Both cited comments contradict code/docs |
| F11 | CONFIRMED | Low | Low (Medium defensible) | Scheme-less **and** `http` bases break the shared session |
| F12 | CONFIRMED | Low | Low | Up to 25 MB per video slide downloaded and probed, then discarded |

### F1 — Slideshow budget reservation skips a slide that fits (CONFIRMED, Medium)

- Evidence: `lumen/tiktok_flow.py:443-447` reserves `min(TIKTOK_DOWNLOAD_MAX_BYTES, free)` before
  acquiring the media slot; `:470` freezes that value as the download cap; `:453-457` subtracts
  *actual* bytes only on release.
- Falsification attempt: I first reasoned the cited 6×30 MB repro could not fail; the executable
  harness disproved that. Reservations and releases interleave: after partial releases the
  remaining free space for a waiting slide can be 15 MB while 50 MB of post budget is still
  unused. The harness delivered 5/6 with caps `[15, 50, 65, 75]`, and `[75, 75, 60]` delivered 2/3.
- Impact: a valid slide is dropped for a large post; `:611-618` does send a localized "N of M"
  counter, so the audit's word "silent" is too strong — the *reason* is not shown, and the data is
  still lost.
- Severity: Medium is right (data loss, realistic for live-photo posts).
- **Fix-guidance correction:** "re-evaluate the cap when the media slot is actually acquired"
  is not sufficient as written. While the slide still counts its own frozen reservation,
  `free = post_budget - _reserved` includes it: for `[75,75,60]` after the first two release,
  `free = 60 - 50 = 10`, so a naive re-reservation either keeps the 10 MB cap or waits on its own
  reservation. The reservation must be released before re-reserving, or taken **after** the media
  slot is acquired. Regression test: barrier fake, `[75,75,60]`, assert 3/3 and no cap below a
  slide's size while `actual + size ≤ budget`.

### F2 — 429/`Retry-After` treated as definite failure with `retries=0` (CONFIRMED, Medium)

- Evidence: `lumen/transport_calls.py:210-218` omits `TelegramRetryAfter`; `_tg_is_client_error`
  returns False for `TelegramAPIError` (`:332-347`); the wait at `:605-610` is gated by
  `attempt < retries`. TikTok sends all pass `retries=0`: `tiktok_flow.py:310, 327` (audio),
  `570, 579` (single slide), `592` (media group), `703` (video).
- Falsification attempt: harness with `retry_after=7` and `retries=0` returned `None` in 1 ms,
  no sleep; the same method with `retries=1` waited and succeeded. Structurally confirmed.
- Impact: under flood control a video surfaces "connection timeout or proxy unavailable" and
  audio is dropped silently; a known safe retry window is ignored.
- Severity: Medium is right (user-visible false failure), although the condition is transient.
- Fix precision: treat only `TelegramRetryAfter` specially (429 means not delivered), keep other
  errors on the existing tri-state; cap the wait with `TELEGRAM_FLOOD_SLEEP_MAX_SEC`; do not turn
  upload timeouts into blind retries (see N2).

### F3 — Download failure reported as "no media / content deleted" (CONFIRMED, Medium)

- Evidence: `lumen/tiktok.py:475-551` returns `None` for non-200, cap abort (`516-517`,
  `528-543`), redirect refusal and network exceptions (`547-551`); `tiktok_flow.py:655-662`
  `continue`s on falsy bytes; `:713-723` raises `tiktok_no_media` unless a *declared* size was
  oversized or a send definitely failed.
- Falsification attempt: harness with a play URL, declared `size=0`, and `_download_url_bin`
  returning `None` produced exactly the "content may be deleted" text.
- Impact: a transient network failure or an actual >50 MB video is mislabeled as deleted content.
- Severity: Medium is acceptable; Low–Medium is defensible because there is no data loss beyond
  the download itself.
- Fix: return a typed reason from `_download_url_bin` (ok / too_big / transient / empty) and map
  oversized → `tiktok_too_big`, transient → retry/diagnostic text, empty → `tiktok_no_media`.

### F4 — Canonical URLs always re-resolved through TikTok.com (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:737` unconditionally calls `_resolve_tiktok_short`; the helper at
  `tiktok.py:708-710` is only used inside the resolver (`737`, `757`). The resolver issues HEAD
  (timeout 8 s, `tiktok.py:728`) and, on failure, GET (timeout 10 s, `:747`).
- Falsification attempt: harness counted one resolver call for a canonical URL on which
  `_looks_like_resolved_tiktok_url` returns True.
- Impact: one extra external request per canonical link; up to ~18 s under a hung/blocked
  TikTok.com. No correctness impact.
- Severity: **Low**, not Medium. The audit's Medium only fits if tiktok.com egress is known to be
  degraded (the README lists Telegram, TikWM and Cloudflare as blocked, not tiktok.com). Fix:
  short-circuit canonical `video/photo` URLs (still strip the query), keep resolution for
  `vm./vt.` short links.

### F5 — Music ffmpeg/ffprobe bypass the probe semaphore (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:268` (`_fit_audio_thumbnail`) and `:285`
  (`_probe_audio_duration`) are awaited directly; the cover download's media slot ends at `:263`.
  Video probes use `bot._tiktok_probe_semaphore` (`:502`, `:674`).
- Impact: N concurrent music sends across chats spawn up to 2N processes outside the documented
  2-slot probe cap (`bot.py:1038-1042`) on a 2-core container.
- Severity: Low. Fix: wrap both calls in the probe semaphore (see also N3 for memory).

### F6 — Slide-download concurrency is subsumed by the global media slot (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:466-467` nests `_media_download_slot` inside the slide semaphore;
  `bot.py:834-836` default `MEDIA_GLOBAL_CONCURRENCY=2`; `:1043-1045` default slide cap 8. The
  suite documents the effect (`tests/test_bot_tiktok.py:945-947` replaces the slot).
- Falsification attempt: 11 slides with the real slot measured `max_concurrent=2`.
- Precision: the knob still limits how many slide tasks wait on the media slot, but the
  documented "Max slideshow slides downloaded in parallel = 8" (`docs/ENVIRONMENT.md:163`) is
  false at defaults. Severity Low (drift, not data loss).

### F7 — Redundant DSP page fetch; unthrottled DSP/iTunes (CONFIRMED, Low)

- Evidence: `tiktok.py:831-851`: after valid hydration markup the loop does not `break`, so both
  user agents fetch; `:852-861` only then returns. `_fetch_dsp_track_metadata` (`:913-940`) and
  `_itunes_track` (`:865-910`) never call `_tikwm_throttle` or any limiter.
- Falsification attempt: harness with a valid hydration page and no `tt2dsp` counted 2 fetches.
- Impact: two 6 s-timeout page fetches per original-sound track; a burst hits TikTok/iTunes
  without the ~1.1 s TikWM spacing, inviting anti-bot blocking. Severity Low.

### F8 — Dead `TelegramEntityTooLarge` branch (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:781, 786` handle it, but every TikTok send goes through `_tg_call`,
  which classifies it as a client error (`transport_calls.py:216, 541-546`) and breaks with
  `None`; the exception never reaches `handle_tiktok`.
- Falsification attempt: harness raised `TelegramEntityTooLarge` inside a method; `_tg_call`
  returned `None` (no raise).
- Impact: misleading branch and test gap; the real "too large" behavior is the declared-size skip
  and `hit_size_limit`. Severity Low.

### F9 — Value-copy import of `TIKTOK_DOWNLOAD_MAX_BYTES` (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:23-24` imports by value; `:445` uses that binding. Canonical value:
  `tiktok.py:383`; startup log reads the canonical (`bot.py:1706`).
- Falsification attempt: setting `lumen.tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = 10` left the
  orchestration cap at `78,643,200` (75 MB).
- Impact: patch seam mismatch; a future runtime change would silently diverge. Severity Low.

### F10 — Stale/contradictory comments (CONFIRMED, Low)

- `bot.py:1284-1291` claims TikTok names below are re-exported for tests; no such names exist
  (grep of `tests/` finds no `bot.handle_tiktok`, `bot.TIKTOK_*`, etc.).
- `lumen/message_core.py:1029-1032` says `TIKTOK_GROUP_REQUIRE_MENTION=1` "does not restrict
  passive group audio to mentions"; `:1032` returns `bool(...)`, and
  `docs/ENVIRONMENT.md:165` says the opposite (passive-only). Harness: env=1 → passive-only True.
- Severity Low (documented drift; no behavior defect).

### F11 — `TIKWM_API_BASE_URL` lacks scheme normalization (CONFIRMED, Low; Medium defensible)

- Evidence: `bot.py:339-347` only strips whitespace/trailing slash; `transport_calls.py:106-127`
  passes all TikWM candidates into `proxy_auth_middlewares`; that function
  (`telegram_transport.py:141-168`) raises unless every base is `https`, has a hostname and no
  credentials/query/fragment. Contrast `transport_calls.py:707-725`, which normalizes the
  Telegram base.
- Falsification attempt: `proxy.example.com` and `http://proxy.example.com` both raise
  `ValueError`; `_get_http_session()` with a scheme-less candidate raised the same error.
- Precision: it is not only scheme-less values — remote plain `http` also fails (unlike Telegram,
  which is upgraded), and **any** bad fallback in `TIKWM_API_BASE_URL_FALLBACKS` breaks the
  session even if the primary is valid, because the whole list is passed to the middleware.
- Impact: one env typo breaks TikTok **and** every consumer of the shared session (`/diag`,
  `/selftest`, read_page, search, routes, streaming). Severity Low is defensible for a
  misconfiguration, but Medium is defensible because the blast radius is process-wide and the
  failure is lazy, not at startup. Fix: normalize/validate both TikWM variables at import and
  fail loudly, or drop invalid entries before middleware construction.

### F12 — Oversized video slides downloaded then discarded (CONFIRMED, Low)

- Evidence: `tiktok_flow.py:459-475` caps at the reservation (up to `TIKTOK_DOWNLOAD_MAX_BYTES`
  = 75 MB); `:499-505` probes every video slide; `:511-514` then discards > 50 MB
  (`_TG_VIDEO_MAX_BYTES`, `:49`).
- Falsification attempt: a 60-unit video slide was downloaded with `cap=75` and skipped at 50.
- Impact: up to ~25 MB per slide downloaded and buffered, plus a temp file and ffprobe/ffmpeg run
  on data that is thrown away. Severity Low. Fix: classify from the first bytes and cap
  video-slide downloads at 50 MB; at minimum check the size before probing.

## 3. Re-audit of the audit's rejected candidates

18 of 20 remain correctly rejected; 2 are partially re-opened as new findings.

| Audit candidate | Cross-check | Reason |
|---|---|---|
| SSRF / DNS rebinding gap | **Still rejected** | Preflight `getaddrinfo` off-loop (`tiktok.py:394-414`, `495`), connector-level `_PublicOnlyResolver` on the shared session (`425-450`, `transport_calls.py:110-119`), per-hop redirect checks (`460-472`, `507-515`). Tests cover mixed/private resolutions and redirects. The `docs/SECURITY_MODEL.md` read-page residual is a different route (`/read`), not TikTok media. |
| Resolver drops private/empty results | Still rejected | Fail-closed is the intended behavior; mixed sets keep only public entries. |
| Redundant final-host check in `_download_url_bin` | Still rejected | Defense in depth for stubs/backstop; no false refusal demonstrated. |
| Chunking 1/11/21/31 | Still rejected | `tiktok.py:87-96` yields 2–10 sized groups (11→9+2, 21→10+9+2, 31→10+10+9+2); tested. |
| Localization 20× vs 25× | Still rejected | Programmatic check: all 14 `tiktok_*` keys resolve in all 25 `SUPPORTED_LANGS`; no English fallback gap. |
| Guest `_t` creates chat state | Still rejected | `_handle_message_core` calls `get_state` before the TikTok fork (`message_core.py:1423`); `_answer_guest_text` itself uses `_t_no_create` for its title. |
| `_send_tiktok_music` assumes MP3 / mutagen may fail | Still rejected | Mutagen failures are suppressed (`tiktok.py:356-368`) and the original bytes are sent. |
| TikTok excluded from daily quota | Still rejected | Dated owner decision (`message_core.py:1406-1413`), documented, still behind the 5/30 s rate limit and the media slot. |
| Global media slot starves albums/others | Still rejected | Intended process-wide memory cap, documented; no deadline violation proven for albums. |
| **TikTok path may exceed `MESSAGE_TOTAL_BUDGET_SEC`** | **Re-opened → N1** | The path never reads the deadline; the sum of per-stage timeouts is far above 90 s (harness with an expired deadline still fetched/downloaded). Low severity, owner decision on whether per-stage caps are acceptable. |
| Group TikTok downloaded by default | Still rejected | Documented; `TIKTOK_GROUP_REQUIRE_MENTION=1` restricts it; comment drift is F10. |
| Russian `wmplay`/`standard` labels | Still rejected | Log-only (`tiktok_flow.py:641-644`); style, not behavior. |
| `res.get("code") == 0` accepts JSON `false` | Still rejected | `data` must still be a dict and is normalized; no exploit. Non-dict `res` is caught by the request-level `except`. |
| WebM slides named `.mp4` | Still rejected | Telegram/ffprobe classify by content; no failure reproduced. |
| Fragile `_probe_video_dimensions` parsing | Still rejected | `N/A` handled; `nan`/`inf` would raise inside the outer `except` and degrade to 0, not crash. |
| DSP cache FIFO eviction | Still rejected | 500-entry best-effort cache; a miss only re-fetches. |
| **`_download_url_bin` duplicates memory** | **Partially re-opened → N3** | The chunk-list+join copy is acceptable, but the music path holds two full track copies after the slot is released; a distinct, actionable optimization. |
| Sending audio alongside every video | Still rejected | Documented feature. It does keep the per-chat lock for the optional audio (bounded by 60 s + send timeout); a design tradeoff, not an incorrect output. |
| Extra TikWM retry when one mirror 403 and the other returns a business error | Still rejected | At most one extra throttled request; no user-visible impact. |
| TikWM fallback duplicates not deduped | Still rejected | Operator configuration; cosmetic inefficiency. |

## 4. New confirmed findings

| ID | Severity | Category | Location | Trigger → impact |
|---|---|---|---|---|
| N1 | Low | robustness / DoS | `tiktok.py:288,294,507-508,728,747`; `tiktok_flow.py:163-166,299-328,564-595,700-707`; `message_core.py:458-459,509-510`; `bot.py:963-965` | The TikTok path never reads `_msg_remaining_sec()` and never checks `_stream_stop_requested`. Per-stage timeouts sum far above `MESSAGE_TOTAL_BUDGET_SEC` (90 s): resolution ≤6×8 s + 6×10 s, metadata ≤2 endpoints×2 rounds×12 s, each download 60 s and up to 6 redirect hops, music 60 s, sends 25 s each. A partial egress outage holds the per-chat lock well past the ceiling; other messages get "busy", `/stop` is a no-op, and the status bubble self-stops at 300 s while work continues. Harness: with the deadline already expired, resolution + metadata + one download still ran. Fix: thread the remaining message budget into resolution/metadata/download/send and check the Stop flag between stages. |
| N2 | **Medium** | bug / silent loss | `limits.py:136` (25 s); `tiktok_flow.py:564-572,574-580,587-595,700-707,299-311`; `transport_calls.py:514-528`; `bot.py:1031`; `tiktok.py:84` | A media upload that exceeds `TELEGRAM_MEDIA_TIMEOUT` (25 s) raises `asyncio.TimeoutError`; `_tg_call` maps it to `_TG_UNKNOWN`; the slideshow/video/audio paths treat "not `None`" as success. Threshold: 50 MB in 25 s ≈ 16 Mbit/s sustained; a media group can carry 10×10 MB (photos) or up to 10×50 MB (live-video slides), so normal large posts can exceed it on ordinary links. Impact: a whole group/video/audio is silently not delivered, no error, no next-quality fallback, and the log says "delivered". Harness: `_tg_call` returned `<tg:unknown-outcome>`; `_try_send_tiktok_slideshow` returned `True` with a timed-out `send_photo` and no error. Fix: size-aware/longer timeout for TikTok sends, and/or distinguish an aborted upload (body not fully sent) from a delivered-but-unanswered request; regression test with a fake slow send. |
| N3 | Low | optimization / resource | `tiktok_flow.py:159-167,262-263,268,275-285`; `bot.py:834-836,1038-1042` | The music download releases the media slot, then the code keeps `music_bytes` (≤50 MB) alive while writing a temp file and reading `tagged_music_bytes` (a second ≤50 MB buffer); ffmpeg cover resize and ffprobe duration run outside both the media slot and `_tiktok_probe_semaphore`. N concurrent music sends → ~100 MB×N and 2N subprocesses outside the documented global media cap. Fix: `music_bytes = None` after the temp write (or download to a temp file), and wrap the cover/duration tools in the probe semaphore (F5). |
| N4 | Low (intent ambiguous) | robustness | `tiktok.py:831-861` (non-200 `continue`, no hydration → `_DSP_DISABLED_UNTIL = now+300`), `:926-931` (no negative cache while paused) | Any non-200 DSP page response (404 for a removed/private post, 5xx) sets a **global 5-minute** DSP cooldown, not just an anti-bot/no-markup response. Harness: one 404 disabled DSP for 300 s; a second unrelated track made zero requests. Impact: after one such post, exact music titles/artists/covers fall back to TikWM's "original sound - handle" for every chat for 5 minutes. Fix: set the global cooldown only for 403/429/5xx/network (or rate-limit instead of a hard disable); treat 404 as per-content. Regression: fake 404 then a second track still fetches. Uncertainty: whether TikTok answers datacenter IPs with 404 (possibly the intended anti-bot signal); live behavior not verifiable offline. |
| N5 | Low | documentation / behavior claim | `lumen/system_prompt.py:14`; `tiktok.py:118-163`; `README.md:50` | The persona says TikTok downloads are "without watermarks" unconditionally; the code falls back to `wmplay` (watermarked) when HD/standard are missing or fail, and the README correctly says "where possible". Impact: the bot can promise a clean file and deliver a watermarked one. Owner-only change (protected file); align the prompt with "where possible". |

## 5. Candidates I rejected as false positives

| Candidate | Why rejected |
|---|---|
| DSP `/video/<photo_id>` 404 frequency as a separate bug | The global-cooldown behavior is N4; whether TikTok 404s (vs redirects to `/photo/` with a 200 hydration page) needs live evidence. No separate claim. |
| 25 s send timeout for ordinary small media | The suite's normal payloads (images/audio) are far below the threshold; N2 is about large TikTok media only. |
| Music delivery keeps the per-chat lock after the video is sent | Deliberate ordering with a bounded download/send; changing it alters the feature contract. Not an incorrect output. |
| `Accept: application/json` sent on media downloads (`handle_tiktok` headers reused) | CDNs serve by path; no failure reproduced and no security impact. Hygiene at most. |
| `_host_resolves_to_public` can block a default-executor thread on slow DNS | Bounded by the OS resolver; no leak or starvation demonstrated; the connector resolver is the actual gate. |
| Proxy `resolveTarget` encoded dot-segment bypass | The pathname comes from a parsed `URL`; the fixed host prefix is re-attached; no host escape demonstrated. |
| `TIKTOK_DOWNLOAD_MAX_BYTES` doc says it caps "cover or music" | Actual music (50 MB) / cover (2 MB) caps are lower; the documented value is a hard maximum, not a false claim. |
| `skipped_slides` double-counts unsupported image bytes | Log-only counter; the user-facing number uses `len(media_items)`. |
| `send_media_group` failure after earlier chunks | A definite failure raises and is surfaced; `_TG_UNKNOWN` is intentionally treated as delivered to avoid duplicates (N2 covers the timeout overlap). |
| `StatusMessage.start_action` failure → error reply path | `_status_message(None)` and `_edit_message_quietly(None)` return False; `_safe_reply` follows. |
| Non-dict TikWM JSON / non-dict iTunes results | Caught by the request-level `except` / explicit `isinstance` and degraded. |
| `TIKWM_API_BASE_URL` with port/path/userinfo beyond the scheme issue | Middleware validation rejects them; that is F11's class (fail loudly at startup). |
| `TIKTOK_GROUP_REQUIRE_MENTION` accepts only `"1"` | Documented as `0`/`1`; intentional. |
| Stripping the query after resolution | Harmless; F4 recommends stripping before the short-circuit. |
| `wmplay` Russian label strings | Log-only; style. |
| `music_duration` 0 when ffprobe fails | Telegram shows 0:00 but the audio is delivered; known fallback, not a new defect. |
| `_download_url_bin` performs one DNS check per hop/slide | Cached at the connector for 300 s; cost is bounded and not user-visible. |

## 6. Consolidated fix list and regression tests

Ordered by risk/effort; each item names the owner and the test that must fail before the fix.

1. **N2 — silent upload loss (Medium).** Make the TikTok send timeout payload-aware (or remove the
   `wait_for` wrapper for uploads and rely on aiohttp's body-write classification), and do not let a
   provably aborted upload be reported as delivered. Test: a fake `send_photo`/`send_video`/
   `send_audio` slower than the configured timeout must not yield `True`/silent success; a normal
   payload must still succeed.
2. **F2 — 429 with `retries=0` (Medium).** Treat only `TelegramRetryAfter` as definite-not-delivered
   and allow one `Retry-After`-bounded retry (cap by `TELEGRAM_FLOOD_SLEEP_MAX_SEC`) without
   changing the tri-state for other errors. Tests: `_tg_call` with `retries=0` waits once and
   succeeds; a timeout/reset still yields `_TG_UNKNOWN`/`None` as today; audio does not duplicate.
3. **F1 — slideshow budget (Medium).** Take the reservation **after** acquiring the media slot, or
   release the current reservation before re-reserving. Keep the post budget cap. Tests: the
   `[75,75,60]` and 6×30/200 barrier scenarios deliver all slides; no cap below a slide's size while
   `actual + size ≤ budget`; the existing "wait instead of drop" test still passes.
4. **F3 — error mapping (Medium).** Return a typed download result/reason; map oversized →
   `tiktok_too_big`, transient → a retry/diagnostic message, empty → `tiktok_no_media`. Tests for
   each branch, including actual-size > cap with declared size 0 and network `None`.
5. **F4 + F11 — resolution short-circuit and TikWM base validation (Low).** Skip
   `_resolve_tiktok_short` for canonical `video/photo` URLs (strip query); normalize/validate
   `TIKWM_API_BASE_URL` and every fallback at import (or filter invalid entries before the
   middleware). Tests: resolver not called for `…/@u/video/123`, called for `vm.tiktok.com`; a
   scheme-less/`http` base is normalized or rejected at startup without breaking
   `_get_http_session`; a bad fallback does not break the shared session.
6. **F5 + N3 — music resource caps.** Wrap `_fit_audio_thumbnail` and `_probe_audio_duration` in
   `bot._tiktok_probe_semaphore`; drop the second full track copy after the temp write. Tests:
   N concurrent music sends never exceed the probe cap; peak retained bytes per send are one
   track buffer (structural/bytes check).
7. **F6 + F7 + F12 — concurrency/docs and DSP/slide waste.** Correct
   `docs/ENVIRONMENT.md` for the real slide parallelism (2 at defaults) or make the media slot the
   outer bound; `break` the DSP loop on valid hydration without a DSP id and add a light DSP/iTunes
   throttle; cap video-slide downloads at 50 MB (and check size before probing). Tests: real
   concurrency equals the documented value; one DSP fetch for an original-sound track; a 60 MB
   video slide is not fully downloaded/probed.
8. **N1 — message deadline and Stop (Low, owner decision).** Thread the remaining message budget
   into the TikTok stages and check `_stream_stop_requested` between them. Test: an expired
   deadline stops before any network call and answers honestly; `/stop` aborts a slow download.
9. **N4 — DSP 404 cooldown (Low).** Set the global cooldown only for 403/429/5xx/network; treat
   404 as per-content. Test: fake 404 then a second track still fetches; 403 still cools down.
10. **F8 + F9 + F10 + N5 — cleanup.** Remove the dead `TelegramEntityTooLarge` branch (or map sizes
    explicitly), read `TIKTOK_DOWNLOAD_MAX_BYTES` through `lumen_tiktok`, fix the stale comments,
    and align the system-prompt watermark claim (protected file; owner approval).
    Tests: the seam read-through, the comment/source-text checks, and the prompt-text check.

**Owner-only live checks (cannot be automated here):** real upload throughput against the 25 s
send budget; Telegram flood behavior; the DSP page response for a photo-post id; TikWM 403/proxy
fallback; and whether a `wmplay` fallback ever reaches users.

## Appendix — verification limits

- No live TikTok, TikWM, iTunes or Telegram calls; no `.env`, credentials or state read.
- Budget tests used scale-equivalent byte sizes; the failure is threshold-based, and the
  deterministic `[75,75,60]` case reproduces the defect without timing luck.
- The N2 harness used a 20 ms stand-in for the 25 s timeout to demonstrate the mapping; the trigger
  threshold (≈16 Mbit/s for 50 MB) is arithmetic from `limits.py:136` and `bot.py:1031`.
- The N4 harness established the 404 → 300 s global cooldown and the zero-request second track;
  whether TikTok's own 404 is anti-bot or per-content is not verifiable offline.
