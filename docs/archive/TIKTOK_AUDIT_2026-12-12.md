# TikTok Subsystem Audit — 2026-12-12

Read-only audit of every TikTok-related code path in the Lumen repository. No product
code, tests, config or protected files were modified. The only artifact produced is this
report.

Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`).
Runtime baseline used: `C:/Dev/lumen/.venv/Scripts/python.exe`.

## 1. Scope and method

### 1.1 Method

1. Read `AGENTS.md`, then the required docs: `docs/PIPELINES.md` (TikTok section),
   `docs/ARCHITECTURE.md`, `docs/INVARIANTS.md`, `docs/SECURITY_MODEL.md`,
   `docs/ENVIRONMENT.md`, `docs/ROUTING_AND_SEARCH.md`, `docs/OPERATIONS.md`, `README.md`.
2. Pass 1 — inventory: case-insensitive search for `tiktok`, `tikwm`, `tt2dsp`, `hdplay`,
   `wmplay`, `live_images`, `music_info`, `itunes`; then traced every hit to callers and
   callees (including `bot.py`, `lumen/*.py`, `proxy/`, `worker/`, tests, docs).
3. Pass 2 — fresh search from the document root (not from notes), re-reading each file in
   full, plus targeted edge-case reasoning (slides 1/11/21/31, zero/oversized sizes,
   redirects, music pages, guests, photo vs video posts).
4. Executable verification where safe: an inline harness drove the real
   `_try_send_tiktok_slideshow` and `_send_tiktok_single_video` with fakes, and another drove
   `_tg_call` with a `TelegramRetryAfter`. No network, no bot started, no secrets read.
5. Baseline: targeted pytest + pyflakes (section 1.4).

The second pass produced no new confirmed findings beyond those below and fully accounted
for every TikTok file/function, so the stopping condition was met.

### 1.2 Inventory

| File / area | TikTok functions or responsibilities | Audited |
|---|---|---|
| `lumen/tiktok.py` | Mechanics: `_original_sound_label`, `_chunk_tiktok_media_items`, `_looks_like_video_bytes`, `_slideshow_slide_urls`, `_tiktok_video_candidates`, `_tikwm_throttle`, `_log_safe_url`, `_safe_code_for_log`, `_decimal_id`, `_read_capped_body`, `_fetch_tikwm_media_data`, `TikTokUserFacingError`, `_tiktok_music_page_id`, `_write_mp3_tags`, `_env_number_or_default` (module init), `_host_resolves_to_public`, `_resolve_result_is_public`, `_PublicOnlyResolver`, `_checked_redirect_url`, `_download_url_bin`, `_communicate_process`, `_probe_audio_duration`, `_probe_video_dimensions`, `_generate_video_thumbnail`, `_probe_and_thumbnail_from_path`, `_write_file_sync`, `_probe_and_thumbnail_from_bytes`, `_looks_like_resolved_tiktok_url`, `_resolve_tiktok_short`, `_cache_dsp_track`, `_find_tt2dsp_song_id`, `_extract_tt2dsp_song_id`, `_tiktok_dsp_song_id`, `_itunes_track`, `_fetch_dsp_track_metadata` | Yes |
| `lumen/tiktok_flow.py` | Orchestration: `_static_image_extension`, `_status_message`, `_status_set`, `_status_stop`, `_status_delete`, `_write_and_tag_mp3_sync`, `_read_file_sync`, `_fit_audio_thumbnail`, `_send_tiktok_music`, `handle_tiktok_sound`, `_normalize_tikwm_media_data`, `_fetch_tikwm_media_data_with_proxy_fallback`, `_try_send_tiktok_slideshow` (nested `_reserve_budget`, `_release_budget`, `_download_slide_bounded`, `_probe_bounded`), `_send_tiktok_single_video`, `handle_tiktok` | Yes |
| `bot.py` | `TIKWM_API_BASE_URL`, `_TIKWM_API_BASE_URL_FALLBACKS`, `_tikwm_proxy_candidates`, `TIKTOK_GROUP_REQUIRE_MENTION`, `MEDIA_GLOBAL_CONCURRENCY`, `_media_semaphore`, `_media_download_slot`, `TIKTOK_SLIDESHOW_MAX_ITEMS`, `TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES`, `TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY`/`_tiktok_probe_semaphore`, `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY`/`_tiktok_slide_download_semaphore`, `TIKTOK_SLIDESHOW_MAX_BYTES`, startup `[setup] TikTok limits` log, stale re-export comments | Yes |
| `lumen/transport_calls.py` | `_get_http_session` (shared aiohttp session, `_PublicOnlyResolver`, proxy-scope middleware incl. TikWM candidates), `_tg_call`, `_TG_CLIENT_ERRORS`, `_tg_retry_after_sec`, breaker integration | Yes |
| `lumen/message_core.py` | `_should_only_record_passively` (TikTok group exception), `_handle_message_core` TikTok fork (`wants_tiktok`, quota exemption, `handle_tiktok` call), chat-lock wrapper | Yes |
| `lumen/message_parse.py` | `_TIKTOK_RE`, `extract_url`, `is_tiktok` | Yes |
| `lumen/rich.py` | `is_guest_message`, `_answer_guest_text`, `_safe_reply`, `_edit_message_quietly`, `_delete_message_quietly` | Yes |
| `lumen/status.py` | `StatusMessage.start_action`, `set_action`, `stop`, `delete`, `_tick` (status bubble used by TikTok) | Yes |
| `lumen/chat_state.py` | `_t`, `_chat_lang`, `_t_no_create` (TikTok messages/status) | Yes |
| `lumen/lang.py` | 14 `tiktok_*` keys; verified present in all 25 language packs | Yes |
| `lumen/telegram_transport.py` | `proxy_auth_middlewares` (TikWM secret scoping; `tikwm.com` excluded) | Yes |
| `lumen/commands.py` | `/selftest` TikWM probe; imports `_communicate_process` from `lumen.tiktok` | Yes |
| `lumen/admin.py` | `/diag` TikWM probe, `probe_url` | Yes |
| `lumen/system_prompt.py` | TikTok feature description to the model | Yes |
| `lumen/media_flow.py` | Uses `_media_download_slot`; TikTok-cap comment | Yes |
| `lumen/images.py` | `"tiktok"` → 9:16 aspect hint (draw pipeline, tangential) | Yes |
| `Dockerfile` (protected, read only) | static `ffmpeg`/`ffprobe` from `mwader/static-ffmpeg:9.0` | Yes |
| `requirements.txt` | `aiohttp==3.14.5`, `mutagen==1.48.1` | Yes |
| `proxy/proxy.ts`, `proxy/proxy_test.ts` | Deno relay allowlist (`www.tikwm.com`, `tikwm.com`), `redirect: "error"` | Yes |
| `worker/worker.ts` | Workers relay allowlist, manual redirect rejection | Yes |
| `tests/test_bot_tiktok.py` | 185 TikTok tests | Yes |
| `tests/test_lumen_status.py`, `tests/test_audit_fixes_17_11.py`, `test_audit_fixes_30_11.py`, `test_audit_fixes_r24.py`, `tests/test_bot_transport.py`, `tests/test_bot_state.py`, `tests/test_bot_commands.py`, `tests/conftest.py`, `tests/bot_test_helpers.py` | TikTok coverage, fakes, env neutralization, DSP/throttle/semaphore resets | Yes |
| `docs/*`, `README.md`, `eval/tasks.json`, `eval/RESULTS.md` | Stated behavior/limits; eval task `tiktok-dns-private-ips` | Yes |

### 1.3 Runtime topology understood

`handle_tiktok` (called from `_handle_message_core`, already under `_run_under_chat_lock`)
resolves the URL, fetches TikWM metadata through proxy candidates, normalizes untrusted JSON,
then either sends a slideshow (parallel downloads under a post byte budget + media slot,
magic-byte video detection, ffprobe/ffmpeg probing) or a single video (HD → standard →
watermarked), and finally sends the extracted audio track. Delivery goes through `_tg_call`
(breaker/timeout/flood handling). SSRF defense is three-layered: preflight
`_host_resolves_to_public`, `_PublicOnlyResolver` on the shared connector, and manual
redirect-hop validation.

### 1.4 Baseline (run, not assumed)

| Check | Command | Result |
|---|---|---|
| TikTok suite | `pytest tests/test_bot_tiktok.py -q` | **185 passed**, 1 warning, 3.10s (rc=0) |
| Adjacent suites | `pytest tests/test_lumen_status.py tests/test_bot_transport.py tests/test_audit_fixes_17_11.py tests/test_audit_fixes_30_11.py tests/test_audit_fixes_r24.py -q` | **419 passed**, 6 warnings, 26.85s (rc=0) |
| TikTok state tests | `pytest tests/test_bot_state.py -k tiktok -q` | **6 passed**, 525 deselected (rc=0) |
| pyflakes | `pyflakes bot.py lumen/tiktok.py lumen/tiktok_flow.py tests/test_bot_tiktok.py` | **clean**, rc=0 |

Environment note (not a product finding): the first `pytest` invocation exited during
pytest's Windows temp-dir cleanup (`PermissionError: ...\pytest-current`) after the tests
themselves had run. Re-running with `--basetemp` inside the worktree gave the green result
above. No baseline is red; there are no blockers.

## 2. Architecture assessment

**Strengths**

- Clean split: `lumen/tiktok.py` is Telegram-free mechanics; `lumen/tiktok_flow.py` touches
  Telegram; `bot.py` is the composition root. Function-local `import bot` / `import
  lumen.tiktok as ...` keeps the patch seams correct (tests patch the namespace where the
  name is read), and the `sys.modules.setdefault("bot", ...)` alias is preserved.
- External JSON is normalized once (`_normalize_tikwm_media_data`, plus re-normalization in
  `_send_tiktok_music`) before orchestration; magic-byte typing is used instead of trusting
  content type. Candidates handle non-string/relative/protocol-relative/unparsable URLs.
- SSRF/DNS-rebinding: preflight `getaddrinfo` (off-loop) plus a connector-level
  `_PublicOnlyResolver` on every resolution closes the TOCTOU gap; redirects are followed
  manually with per-hop scheme+host checks. Reads are byte-capped (`_read_capped_body`,
  JSON 1 MB, DSP page 2 MB, iTunes 1 MB). Logging is redacted via `_log_safe_url`,
  `_safe_code_for_log`, `_decimal_id`; diagnostics log counters, never signed URLs.
- Resource lifecycle is deliberate: shared media semaphore (per event loop), per-slide and
  per-probe semaphores, a post byte budget with reservations, bounded `communicate()` drain,
  process kill on timeout/cancel, temp-dir usage, DSP task cancellation in `finally`
  (with correct `current_task().cancelling()` re-raise).
- Error model: `TikTokUserFacingError` separates user-visible text from raw exceptions;
  unknown Telegram delivery (`_TG_UNKNOWN`) prevents duplicate media sends.

**Weaknesses / hidden contracts**

- Two concurrency knobs overlap: slides acquire `_tiktok_slide_download_semaphore` (8) but
  each download is also inside `_media_download_slot` (global 2), so production slide
  parallelism is 2 ([F6]). The test suite sidesteps this by removing the media slot.
- The slideshow byte budget reserves worst-case slots up front and never re-evaluates after
  gaining a media slot; actual-only accounting later can under-cap a slide ([F1]).
- `TIKTOK_DOWNLOAD_MAX_BYTES` is imported by value into `tiktok_flow` ([F9]); patching the
  owning module attribute does not affect orchestration.
- Sends use `retries=0`, but `_tg_call` does not special-case 429/`Retry-After`, so flood
  control is treated as definite failure ([F2]).
- The download helper collapses every failure to `None`, so orchestration cannot distinguish
  "oversized", "network", and "genuinely empty" ([F3]).
- Comment drift: `bot.py:1284-1290` claims re-exports that do not exist; `message_core.py`
  comment contradicts the `TIKTOK_GROUP_REQUIRE_MENTION` branch ([F10]).
- The per-message deadline (`MESSAGE_TOTAL_BUDGET_SEC`) is consumed by search/streaming;
  the TikTok path does not consult it, but every individual download/probe is capped, so no
  confirmed violation was established (see rejected list).

## 3. Confirmed findings

Severity counts: **Critical 0 · High 0 · Medium 4 · Low 8**.

| ID | Severity | Category | Summary | Evidence |
|---|---|---|---|---|
| F1 | Medium | bug | Slideshow reservation under-caps a slide, silently dropping a slide that fits the post budget | `tiktok_flow.py:439-475`; repro below |
| F2 | Medium | bug | TikTok sends (`retries=0`) drop 429 flood responses without honoring `Retry-After`; user sees a false transport error / audio silently missing | `transport_calls.py:503-610`; `tiktok_flow.py:310,327,570,579,592,703` |
| F3 | Medium | bug | Download failure (network or actual size over cap) is reported as "no media / content deleted" | `tiktok_flow.py:661-663,713-723` |
| F4 | Medium | performance | Canonical post URLs are always re-resolved through TikTok.com; up to ~18 s wasted when TikTok.com is slow/blocked, plus one needless request per link | `tiktok_flow.py:737`; `tiktok.py:708,713-766` |
| F5 | Low | performance | Music thumbnail/duration ffmpeg+ffprobe run outside the probe semaphore/media slot, so concurrent music sends can spawn unbounded subprocesses | `tiktok_flow.py:268,285`; `bot.py:1040-1042` |
| F6 | Low | architecture | `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY` (8) is subsumed by `MEDIA_GLOBAL_CONCURRENCY` (2); docs/config imply parallelism that never happens | `tiktok_flow.py:466-467`; `bot.py:836`; test comment `tests/test_bot_tiktok.py:945-947` |
| F7 | Low | performance | DSP page is fetched with a second UA even when valid hydration JSON has no DSP track; DSP/iTunes calls are not throttled | `tiktok.py:831-858` |
| F8 | Low | architecture/test-gap | `TelegramEntityTooLarge` branch in `handle_tiktok` is dead (`_tg_call` maps it to `None`) and untested | `tiktok_flow.py:781,786`; `transport_calls.py:216` |
| F9 | Low | architecture | `TIKTOK_DOWNLOAD_MAX_BYTES` imported by value into `tiktok_flow`; patch seam mismatch with `lumen.tiktok` | `tiktok_flow.py:24,445` |
| F10 | Low | architecture | Stale/misleading comments (nonexistent TikTok re-exports; group-mention comment contradicts code) | `bot.py:1284-1290`; `lumen/message_core.py:1029-1032` |
| F11 | Low | robustness | `TIKWM_API_BASE_URL` is not scheme-normalized; a scheme-less value raises `ValueError` in the shared session builder, breaking TikTok **and** every other `_get_http_session` feature | `bot.py:341`; `transport_calls.py:106-127`; `telegram_transport.py:155-165`; contrast `transport_calls.py:707-725` |
| F12 | Low | performance | Video slides download up to the reservation cap (≤75 MB) then are discarded if >50 MB, wasting bandwidth/memory | `tiktok_flow.py:459-475,511-514` |

### F1 — Slideshow post-budget reservation skips a slide that fits

- Location: `lumen/tiktok_flow.py`, `_reserve_budget`/`_release_budget`/`_download_slide_bounded`
  (`439-475`); the cap is `reservation = min(TIKTOK_DOWNLOAD_MAX_BYTES, free)` (`445`) and the
  download is cut with `cap_bytes=reservation` (`470`).
- Path: each slide reserves `min(75 MB, remaining_unreserved_budget)` *before* waiting for a
  media slot, and that reservation is frozen. Reservations are worst-case (75 MB), while
  `post_budget` is decremented by *actual* bytes on release. When actual bytes accumulate, a
  not-yet-run slide can be reserved less than its real size; `_download_url_bin` aborts
  mid-stream and returns `None`, so the slide is skipped even though total actual bytes still
  fit `TIKTOK_SLIDESHOW_MAX_BYTES`.
- Reproduction (inline harness driving the real function with an honest fake that returns
  `None` when `cap_bytes < size`): 6 slides × 30 MB, `TIKTOK_SLIDESHOW_MAX_BYTES=200 MB`,
  `TIKTOK_DOWNLOAD_MAX_BYTES=75 MB` →
  `[tiktok] Slideshow: 1 of 6 slides skipped (failed or over the post size cap).` and
  `[tiktok] Slideshow delivered: 5 of 6 slides ...` although 6 × 30 MB = 180 MB < 200 MB.
  (5 MB–25 MB slides and 10 slides × 15 MB were delivered intact; the defect is size/timing
  dependent, not universal.)
- Impact: silent loss of a valid slide for large live/video slides; the user sees "N of M"
  and a partly-delivered post.
- Fix guidance: re-evaluate the cap when the media slot is actually acquired (reserve against
  *actual remaining* budget then), or reserve a single per-slot share and account at release.

### F2 — 429/`Retry-After` is treated as a definite failure when `retries=0`

- Locations: `lumen/transport_calls.py:488-640` (`_tg_call`); TikTok sends pass `retries=0`
  at `lumen/tiktok_flow.py:310,327` (audio), `570,579` (single slide), `592` (media group),
  `703` (video).
- Path: `TelegramRetryAfter` is not in `_TG_CLIENT_ERRORS` (`210-218`) and is not a network
  error, so it falls through every branch. The `Retry-After` sleep only runs under
  `if attempt < retries` (`605-610`); with `retries=0` it never runs, and `_tg_call` returns
  `None`.
- Executable proof: driving `_tg_call` with a method raising
  `TelegramRetryAfter(retry_after=7)` and `retries=0` logged
  `[telegram] call failed: TelegramRetryAfter` and returned `None` with `elapsed=0.000`, no
  sleep.
- Impact: under Telegram flood control (definite non-delivery) a TikTok video surfaces
  `RuntimeError("Telegram send_video failed: connection timeout or proxy unavailable")`, and
  audio is dropped silently; the bot never waits despite a known safe retry window.
- Fix guidance: treat `TelegramRetryAfter` as definite-not-delivered and allow one bounded
  `Retry-After` wait (or map it to a distinct user message); do not blind-retry other
  failures.

### F3 — Download failure is reported as "no media / content deleted"

- Location: `lumen/tiktok_flow.py:632-723`. `_download_url_bin` returns `None` for every
  failure (network error, mid-stream cap, non-200). `_send_tiktok_single_video` does
  `if not video_bytes: continue` (`661-663`); if nothing was sent and no declared variant was
  oversized, it raises `TikTokUserFacingError(tiktok_no_media)` (`723`), whose text is
  "…TikTok gave neither video nor photos — the content may be deleted or unavailable."
- Executable proof: with declared `size=0` and `_download_url_bin` returning `None` (the same
  value a mid-stream cap or network failure produces), `_send_tiktok_single_video` raised
  `TikTokUserFacingError: Link recognized, but TikTok gave neither video nor photos …`.
- Impact: transient network failures and actually-oversized videos are mislabeled as deleted
  content; users retry against the wrong assumption.
- Fix guidance: make `_download_url_bin` return a reason (e.g., `_DownloadResult`) or raise
  typed errors, and map oversized → `tiktok_too_big`, transient → a retry/diagnostic message,
  empty → `tiktok_no_media`.

### F4 — Canonical URLs are always resolved through TikTok.com

- Location: `lumen/tiktok_flow.py:737` always calls `_resolve_tiktok_short`; the helper
  `_looks_like_resolved_tiktok_url` (`lumen/tiktok.py:708`) exists but is only used *inside*
  `_resolve_tiktok_short` (`737,757`), never to short-circuit at entry.
- Path: for an already-canonical `https://www.tiktok.com/@u/video/123`, the bot still issues a
  HEAD (timeout 8 s) to TikTok.com; on a hung/blocked egress it falls through to a GET
  (timeout 10 s) before returning the original URL, then calls TikWM.
- Impact: up to ~18 s of avoidable latency and an extra external request on every TikTok
  link when TikTok.com is slow/blocked from the container (a condition this codebase already
  handles for the DSP page). Extra load/anti-bot exposure.
- Fix guidance: `if _looks_like_resolved_tiktok_url(url): return url` (still strip the query)
  before any network resolution; keep resolution for short links.

### F5 — Music ffmpeg/ffprobe bypass the probe semaphore

- Location: `lumen/tiktok_flow.py:268` (`_fit_audio_thumbnail`) and `285`
  (`_probe_audio_duration`) run outside `bot._tiktok_probe_semaphore` (and outside the media
  slot, which is released after the audio download). By contrast, video probing acquires the
  semaphore (`_probe_bounded` at `502`, single video at `674`).
- Impact: concurrent music sends across chats can spawn an unbounded number of ffmpeg and
  ffprobe processes on the 2-core Space, the exact class of surge the probe semaphore was
  added to prevent (comment `bot.py:1038-1042`).
- Fix guidance: wrap both calls in `bot._tiktok_probe_semaphore` (or a shared media-CPU
  semaphore).

### F6 — Slide-download concurrency is subsumed by the global media slot

- Location: `lumen/tiktok_flow.py:466-467` nests `_media_download_slot()` *inside*
  `_tiktok_slide_download_semaphore`. `MEDIA_GLOBAL_CONCURRENCY` defaults to 2 (`bot.py:836`),
  while `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY` defaults to 8 (`bot.py:1044`). The suite documents
  the effect: `tests/test_bot_tiktok.py:945-947` replaces `bot._media_download_slot` with a
  no-op because "The global media slot (2) is below the TikTok cap".
- Impact: `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY` and the ENVIRONMENT doc's "Max slideshow slides
  downloaded in parallel = 8" are misleading at defaults; actual parallelism is 2. Also
  affects the single-video path only through the shared 2.
- Fix guidance: either drop the redundant knob, or make the media slot wrap the slide
  semaphore (not vice versa) and document the real ceiling.

### F7 — Redundant DSP page fetch for original-sound tracks; unthrottled DSP/iTunes

- Location: `lumen/tiktok.py:831-858`. When a UA returns valid markup with
  `__UNIVERSAL_DATA_FOR_REHYDRATION__` but no DSP track, `hydration_seen` is set, yet the loop
  continues to the second UA (no `break`), issuing a second page fetch; it returns `None` only
  after both UAs. Neither `_tiktok_dsp_song_id` nor `_itunes_track` uses `_tikwm_throttle` or
  any concurrency cap.
- Impact: every original-sound track costs two TikTok page fetches (6 s timeout each worst
  case); a burst of links can hit TikTok/iTunes without the ~1 req/s spacing applied to
  TikWM, inviting anti-bot blocking (mitigated only by the 5-minute global disable on total
  failure).
- Fix guidance: `break` once valid hydration markup was seen and no DSP id was found; add a
  light throttle/limiter around DSP and iTunes.

### F8 — Dead `TelegramEntityTooLarge` branch

- Location: `lumen/tiktok_flow.py:781,786` handle `TelegramEntityTooLarge`, but every TikTok
  Telegram call goes through `_tg_call`, which classifies `TelegramEntityTooLarge` as a client
  error and returns `None` (`transport_calls.py:216,332-347,541-546`). The exception can never
  reach `handle_tiktok`.
- Impact: misleading code path; the real "too large" behavior is the `send_failed`/next-quality
  loop and the `hit_size_limit` branch, which are not covered by this handler. Low, but a
  maintainability and test-gap trap.
- Fix guidance: remove the dead branch or, better, make the size mapping explicit (see F3).

### F9 — Value-copy import of `TIKTOK_DOWNLOAD_MAX_BYTES`

- Location: `lumen/tiktok_flow.py:24` imports `TIKTOK_DOWNLOAD_MAX_BYTES` by value; `445` uses
  that binding. The canonical value lives in `lumen/tiktok.py:383`.
- Impact: a test or operator patching `lumen.tiktok.TIKTOK_DOWNLOAD_MAX_BYTES` will not change
  orchestration behavior; a future runtime change to the tiktok module would silently diverge.
- Fix guidance: read it as `lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES` (function-local import) as
  the other seams already do.

### F10 — Stale / contradictory comments

- `bot.py:1284-1290`: two comments claim "the names below are needed as `bot.X` by existing
  tests" and "here there is only a re-export", but no TikTok functions/constants are
  re-exported there (only `lumen_tiktok` and, later, `lumen_streaming` imports). No test uses
  `bot.handle_tiktok` etc.
- `lumen/message_core.py:1029-1032`: the comment says `TIKTOK_GROUP_REQUIRE_MENTION=1`
  "does not restrict passive group audio to mentions", while the code
  `return bool(bot.TIKTOK_GROUP_REQUIRE_MENTION)` does restrict (True → passive-only), matching
  `docs/ENVIRONMENT.md`.
- Impact: future maintainers may trust the comments over the behavior. Documented drift per
  `AGENTS.md` ("If code, tests and documents disagree, verify executable behavior, report the
  drift"). Low.

### F11 — `TIKWM_API_BASE_URL` lacks scheme normalization

- Location: `bot.py:341` only does `.strip().rstrip("/")`. `_get_http_session`
  (`transport_calls.py:106-127`) passes `bot._tikwm_proxy_candidates()` into
  `proxy_auth_middlewares`, which raises `ValueError("Proxy base URL must use HTTPS …")` for a
  base whose `urlsplit().hostname` is empty (`telegram_transport.py:155-165`).
- Impact: a scheme-less `TIKWM_API_BASE_URL` (the exact typo `_normalize_telegram_base_url` was
  added to absorb for Telegram, `transport_calls.py:707-725`) now raises at first session
  creation, breaking not just TikTok but every consumer of the shared session (images, search,
  TTS, etc.).
- Fix guidance: route the TikWM base(s) through the same normalization/validation used for the
  Telegram base, and validate early at startup rather than lazily.

### F12 — Oversized video slides are downloaded then discarded

- Location: `lumen/tiktok_flow.py:459-475` downloads each slide with `cap_bytes=reservation`
  (up to 75 MB), then `511-514` discards video slides over `_TG_VIDEO_MAX_BYTES` (50 MB).
- Impact: up to ~25 MB per oversized live-video slide downloaded and buffered for nothing.
- Fix guidance: cap video-slide downloads at `_TG_VIDEO_MAX_BYTES` once the first bytes
  classify the slide as video (or return a prefix and re-stream), avoiding the wasted bytes.

## 4. Rejected candidates (false positives / non-issues)

| Candidate | Why rejected |
|---|---|
| SSRF / DNS rebinding gap in media downloads | Layered defense: `_host_resolves_to_public` precheck (off-loop), `_PublicOnlyResolver` on every connector resolution (closes TOCTOU), manual per-hop redirect validation. Tests `test_public_only_resolver_*`, `test_download_url_bin_*redirect*`, `test_resolve_tiktok_short_refuses_non_public_*` cover it. |
| `_PublicOnlyResolver` dropping private results / empty result set | Correct fail-closed behavior; mixed results keep public only; tested. |
| Redundant final-host check in `_download_url_bin` (`521-525`) | Harmless defense-in-depth for test stubs and a real backstop; not a bug. |
| Slideshow chunking 1 / 11 / 21 / 31 items | `_chunk_tiktok_media_items` borrows from the penultimate chunk, producing valid 2–10 groups; tested at `260-277`. 1 item is handled by the single-item path. |
| Localization incomplete (each `tiktok_*` key appears 20×, not 25×) | Programmatic check: all 14 `tiktok_*` keys resolve to a language-specific string for all 25 `SUPPORTED_LANGS` (the 6-language `STRINGS` plus `LANG_PACKS` split accounts for the 20 literals). No fallback-to-English gap. |
| Guest TikTok `_t` creates chat state / junk index | Unproven and not TikTok-specific: `_handle_message_core` already calls `get_state(message.chat.id)` before the TikTok fork, so any guest message creates state; attributing it to `handle_tiktok`'s `_t` is not supported. |
| `_send_tiktok_music` assumes MP3 / mutagen may fail on non-MP3 | Mutagen failure is caught (`_write_mp3_tags` suppresses and logs) and the original bytes are still sent; TikWM serves MP3. No data loss observed. |
| TikTok excluded from the daily answer quota | Intentional, dated owner decision (`message_core.py:1406-1413`), documented; mitigated by the 5/30 s rate limit and the global media slot. Not a defect. |
| Global media slot starving albums/other features | Intended process-wide memory cap; documented in `docs/ENVIRONMENT.md`. Tradeoff, not a bug. |
| TikTok path may exceed `MESSAGE_TOTAL_BUDGET_SEC` | Budget is consumed by search/streaming; each TikTok download/probe is individually capped (60 s download, 15 s probe, 12 s metadata) and no hard violation was demonstrated. Not confirmed. |
| Group TikTok downloaded by default (privacy) | Intentional and documented; `TIKTOK_GROUP_REQUIRE_MENTION=1` restricts it. |
| Russian `wmplay`/`standard` labels in `_tiktok_video_candidates` | Log-only labels, never user-facing; style, not behavior. |
| `res.get("code") == 0` would accept JSON `false` | Numerically `False == 0`, but `data` is still required to be a dict and is normalized later; no exploitable impact demonstrated. |
| WebM video slides named `.mp4` | ffprobe and Telegram classify by content; no observed failure; cosmetic. |
| Fragile `_probe_video_dimensions` numeric parsing ("nan"/"inf") | ffprobe emits `N/A` for unknown (handled) or numerics; the `nan`/`inf` scenario is speculative and not reproduced. |
| DSP cache FIFO may evict a hot key | Cache is best-effort with a 500-entry cap; a miss only costs a re-lookup; bounded and documented. |
| `_download_url_bin` duplicates memory via chunk list + join | Peak ~2× file size, but bounded by the media slot and per-file caps; acceptable tradeoff, not a defect. |
| Sending audio alongside every video | Documented feature ("video, slideshows and original sound", `README.md`); not a bug. |
| Extra TikWM retry when one mirror is 403 and the other returns a business error | Costs at most one extra throttled request; no user-visible impact. |
| TikWM fallback duplicates among `TIKWM_API_BASE_URL_FALLBACKS` not deduped | Operator configuration; only the primary is deduped. Cosmetic inefficiency, not a defect. |

## 5. Test / coverage gaps

The suite is unusually strong (SSRF, redirects, caps, malformed JSON, concurrency, unknown
delivery, cancellation, DSP caching, 429-free fakes). The confirmed findings above map to
these gaps:

1. **F1** — no test asserts that a slide whose size ≤ per-slide max but > current reservation
   is not dropped when total actual bytes fit the post budget. Existing budget tests use tiny,
   uniform payloads and never hit the under-reservation interleaving.
2. **F2** — no `_tg_call` test with `TelegramRetryAfter` and `retries=0`; tests cover unknown
   delivery, connect timeout, and body-write aborts, but not 429.
3. **F3** — no test distinguishing a mid-stream cap/network `None` from "no media"; the
   `tiktok_too_big` path is tested only for *declared* oversized variants.
4. **F4** — no test that canonical URLs bypass resolution (or that the resolver is not called).
5. **F5** — no concurrency test for music `ffmpeg`/`ffprobe` (only video probing is measured).
6. **F6** — the slide-concurrency test deliberately neutralizes `_media_download_slot`, so the
   real production concurrency (2) is never asserted, and the docs promise 8.
7. **F7** — no test counts DSP page fetches for an original-sound track (second-UA redundancy)
   or asserts DSP/iTunes throttling.
8. **F8** — no test exercises `TelegramEntityTooLarge` through `handle_tiktok` (it is dead).
9. **F9** — no test patches `lumen.tiktok.TIKTOK_DOWNLOAD_MAX_BYTES` and observes
   orchestration (the seam is bypassed).
10. **F11** — no test for a scheme-less `TIKWM_API_BASE_URL` (session-builder `ValueError`,
    startup behavior).
11. Secondary: `tests/bot_test_helpers._FakeTikTokSession.get` asserts at most one TikWM API
    call, which is good, but the fake `_FakeDownloadContent`/caps do not emulate
    reservation-vs-actual accounting, so F1 stayed invisible.

## 6. Recommended fix order and regression tests

Order by risk/effort: stop silent data loss and false errors first, then latency/perf, then
maintainability.

1. **F2 (429 handling)** — in `_tg_call`, classify `TelegramRetryAfter` as
   definite-not-delivered and allow one `Retry-After`-bounded retry when `retries==0`, or map
   it to a distinct outcome so TikTok can show a flood message. Regression test: a method
   raising `TelegramRetryAfter` with `retries=0` waits once (bounded) and either succeeds or
   returns a typed outcome; assert no duplicate send.
2. **F1 (slideshow budget)** — re-reserve against actual remaining budget after acquiring the
   media slot, or reserve a fair per-slot share. Regression test: the 6 × 30 MB / 200 MB
   scenario above must deliver 6/6 and never call a slide download with a cap below its size
   while `actual + size ≤ budget`.
3. **F3 (error mapping)** — return a typed result/reason from `_download_url_bin`; map
   oversized → `tiktok_too_big`, transient → a retry/diagnostic message, empty →
   `tiktok_no_media`. Regression tests for each branch, including actual-size > cap with
   declared size 0.
4. **F4 (resolution short-circuit)** — skip `_resolve_tiktok_short` for canonical post URLs
   (still strip the query). Regression test: resolver is not called for
   `…/@u/video/123`; it is called for `vm.tiktok.com/…`.
5. **F11 (proxy base validation)** — normalize/validate `TIKWM_API_BASE_URL*` like the
   Telegram base; fail loudly at startup, not in the shared session. Regression test:
   scheme-less value is normalized to https (or rejected at startup) without breaking
   `_get_http_session`.
6. **F5 (music CPU bound)** — wrap music ffmpeg/ffprobe in `_tiktok_probe_semaphore`.
   Regression test: N concurrent `_send_tiktok_music` calls never exceed the probe cap.
7. **F6 (concurrency docs/knobs)** — either remove `TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY` or
   re-order so it is the outer bound; update `docs/ENVIRONMENT.md`. Regression test asserting
   real maximum concurrency against the documented value with the real media slot in place.
8. **F7 (DSP)** — `break` on valid hydration without a DSP id; add a light throttle for
   DSP/iTunes. Regression test: one page fetch for an original-sound track; DSP/iTunes
   requests respect spacing.
9. **F12 (wasted slide bytes)** — cap video-slide downloads at `_TG_VIDEO_MAX_BYTES` after
   classification. Regression test: a 60 MB video slide is not fully downloaded before being
   skipped (or is streamed/truncated intentionally).
10. **F8/F9/F10 (cleanup)** — remove the dead `TelegramEntityTooLarge` branch, read
    `TIKTOK_DOWNLOAD_MAX_BYTES` through `lumen_tiktok`, and correct the stale comments.
    Regression tests: a source-text/structural check for the read-through seam and the comment
    fixes; no behavior change expected.

Owner-only checks: real delivery over the Telegram proxy (video HD fallback, 50-item group
chunking, audio tags/duration, flood-control behavior), and a real TikWM 403/blocked scenario
to validate the proxy fallback. These require live credentials and were not run.
