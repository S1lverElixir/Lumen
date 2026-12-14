# TikTok Audit Fixes — Adversarial Review (2026-12-12)

Read-only review of the uncommitted fix diff for the 17 findings in
`docs/archive/TIKTOK_AUDIT_2026-12-12.md` (F1–F12) and
`docs/archive/TIKTOK_AUDIT_CROSSCHECK_2026-12-12.md` (N1–N5). No product code, tests, config or
protected file was edited; no commit was made. The only repository artifact is this report.

Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`).
Runtime: `C:/Dev/lumen/.venv/Scripts/python.exe`. No live network, no `.env`, bot not started.

## 1. Scope, method and diff inventory

### 1.1 Method

1. Read the full uncommitted diff (`git diff`, per file), then the complete changed modules and
   every TikTok caller, not only the new hunks.
2. Tried to falsify each fix: is the root cause gone, are all call sites updated, is the new
   mapping/contract correct, does the fix introduce a regression?
3. Re-derived the risk areas named in the brief (N2 completeness, F1 retry, N1 abort, F2 loop,
   F11 normalization, F3 result contract, F12/F5/N3/F7/N4), then did a fresh second pass.
4. Safe local harnesses outside the repository drove the real functions with fakes (no network,
   `.env` hidden, conftest-equivalent env stubs): N3 buffer lifetime, F1 retry, N2 video unknown,
   N4 negative cache, F11 port/primary, N1 stop status.
5. Ran the targeted suites and the full suite myself (section 1.3).

### 1.2 Diff inventory (12 modified files; 2 untracked audit docs are inputs)

| File | Change | Scope check |
|---|---|---|
| `bot.py` (+78) | F11 normalization/fallback filtering; F6/F10 comments | Within findings |
| `lumen/tiktok.py` (+78) | F3 `_DownloadResult`; F7 DSP/iTunes throttle; N4 404/410 | Within findings |
| `lumen/tiktok_flow.py` (+201) | F1/F3/F4/F5/F9/F12/N1/N2/N3 orchestration | Within findings |
| `lumen/transport_calls.py` (+29) | F2 429 retry, loop rewrite | Within approved transport scope |
| `lumen/system_prompt.py` (2) | N5 watermark wording only | Exactly the authorized line |
| `lumen/message_core.py` (4) | F10 comment | No behavior |
| `docs/ENVIRONMENT.md`, `docs/INVARIANTS.md`, `docs/PIPELINES.md` | F2/F3/F4/F6/F11/F12/N2 docs | Within findings |
| `tests/conftest.py` (+3) | Reset `_dsp_last_request_ts` in the autouse throttle fixture | Correct |
| `tests/test_bot_tiktok.py` (+783) | Regression tests | See section 4 |
| `tests/test_bot_transport.py` (+67) | F2 tests | See section 4 |

No Dockerfile, `.github/*`, `lumen/security.py`, `lumen/router_config.py`, `opencode.json` or
`.dockerignore` edit; no new dependency. The `system_prompt.py` diff is the single N5 phrase.
No unrelated behavior change was found except the two indirect effects listed as R7 and R3.

### 1.3 Verification actually run

| Check | Result |
|---|---|
| `pytest tests/test_bot_tiktok.py tests/test_bot_transport.py tests/test_audit_fixes_30_11.py -q` | **446 passed**, 21.09 s |
| `pytest -q` (full suite) | **3467 passed, 2 skipped**, 118.76 s |
| `pyflakes` on all changed Python modules | **rc=0** |
| N3 harness | events `['write', 'read (old buffer still aliased?)', 'freed', 'send']` → old buffer survives the tagged read |
| F1 harness (budget 135, slide sizes 5 and 60, video cap 50) | slide 1 download caps `[50, 50]` → two attempts |
| N2 video harness (`_tg_call` → `_TG_UNKNOWN`, two quality variants) | no error, `tg_calls=['send_video']` → unknown treated as delivered |
| N4 harness (404, then same sound id) | first caches `None` for the sound; second same-sound video made **0** requests; a different sound worked |
| F11 harness | `proxy.example.com:99999` normalizes and `_get_http_session` raises `ValueError: Invalid proxy base URL`; invalid primary + valid fallback → `_tikwm_proxy_candidates() == ['']` |
| N1 stop harness | `/stop` leaves one status message with `deleted=False, edits=[]` |

Limits: no live TikTok/TikWM/Telegram calls. Byte sizes in harnesses are scaled; the thresholds are
linear. The full suite is green but, as section 4 shows, several new tests do not observe the
defects they are meant to pin.

## 2. Per-finding verdicts

**Counts: 11 FIXED, 5 PARTIAL, 1 NOT FIXED, 0 REGRESSED.**

| ID | Verdict | Evidence and reason |
|---|---|---|
| F1 | **PARTIAL** | Reservation-after-media-slot fixes the original under-cap (`tiktok_flow.py:519-545`); the new retry compares the raw reservation with the 75 MB cap, not the effective 50 MB cap (`:547-562`), so a >50 MB slide can be attempted twice (harness caps `[50,50]`). Retry-success is untested. See R1. |
| F2 | **FIXED** | 429 is handled before the client-error branch, waits once (capped) and retries once even with `retries=0` (`transport_calls.py:547-560`); the loop keeps the old backoff for normal errors (`:624-630`). The 446/3467 runs are green. One low-risk note in R7 (persistent 429 with `retries>=2`). |
| F3 | **FIXED** | `_DownloadResult` keeps the bytes contract and adds `ok/too_big/transient/empty` (`tiktok.py:475-566`); orchestration maps too_big → `tiktok_too_big`, transient → `tiktok_fetch_fail`, empty → `tiktok_no_media` (`tiktok_flow.py:769-840`). Tests cover each reason. |
| F4 | **FIXED** | Canonical `video/photo` URLs bypass the resolver and still have the query stripped (`tiktok_flow.py:854-866`); tests assert resolver-not-called and short-link-called. |
| F5 | **FIXED** | Cover resize and audio duration probe run under `bot._tiktok_probe_semaphore` (`tiktok_flow.py:307-340`); the concurrency test fails pre-fix and passes. |
| F6 | **FIXED** | Documentation/comment now state the real ceiling `min(8, MEDIA_GLOBAL_CONCURRENCY) = 2` (`bot.py:1099-1102`, `docs/ENVIRONMENT.md:163`); no behavior change was needed. |
| F7 | **FIXED** | One DSP page fetch on valid hydration (`tiktok.py:883-897`), shared 1.1 s throttle for the page and iTunes (`:797-820`, `:910-913`); tests pin both. |
| F8 | **FIXED** | The dead `TelegramEntityTooLarge` branch and import are gone (`tiktok_flow.py:900-920`); the size path is tested. |
| F9 | **FIXED** | Reservation reads `lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES` at call time (`tiktok_flow.py:497-500`); the flow value-copy import is removed; the test observes the patched cap. |
| F10 | **FIXED** | Both comments now match code/docs (`bot.py:1341-1345`, `lumen/message_core.py:1029-1032`); no behavior change. |
| F11 | **PARTIAL** | The shared session survives scheme-less/ftp entries, but a bad **port** still passes normalization and makes `proxy_auth_middlewares` raise `ValueError: Invalid proxy base URL` (`bot.py:341-371`). An invalid primary also discards valid fallbacks and silently switches to direct mode (`bot.py:398-409`). Docs say "bare HTTPS origin" while a path is accepted. See R2/R3/R9. |
| F12 | **FIXED** | Slide downloads are capped at `min(reservation, 50 MB)` and over-cap video slides are excluded before probing (`tiktok_flow.py:531-541`, `:590-609`); the test pins the cap and the probe set. The F1 retry can still re-attempt a >50 MB slide (R1). |
| N1 | **PARTIAL** | Stage gates exist (`tiktok_flow.py:72-92`, `:522`, `:744`, `:854`, `:867`), but in-flight resolution/metadata/download/send are not bounded by the remaining budget, and `/stop` leaves a frozen status bubble (`_abort_tiktok_stage` calls only `_status_stop`, `:83-92`; harness: `deleted=False, edits=[]`). See R5. |
| N2 | **PARTIAL** | Slideshow unknown now raises, but the single-video and music paths still treat `_TG_UNKNOWN` as delivered: `if sent_video is None` / `if sent_audio is None` only (`tiktok_flow.py:818-824`, `:370-388`). Harness: no error, one send call, no next quality. `docs/INVARIANTS.md:25` overclaims that an unknown upload "is not reported as delivered". See R6. |
| N3 | **NOT FIXED** | `tagged_music_bytes = music_bytes` (`:327`) aliases the original; `music_bytes = None` (`:336`) does not release it, and the read at `:338` runs while the alias still holds the first buffer (harness: `freed` after `read`). Peak memory is unchanged; the source-order test passes anyway. See R8. |
| N4 | **PARTIAL** | 404/410 no longer arm the global cooldown (`tiktok.py:864-897`), but the 404 now caches `None` **for the sound id** (`:970-974`), so a later video using the same sound never fetches DSP metadata (harness: 0 requests); this is not per-content. See R4. |
| N5 | **FIXED** | `system_prompt.py` changes only the watermark phrase to "without watermarks where possible"; the test checks the phrase and the old wording's absence. |

## 3. Regression and remaining-defect findings

| ID | Severity | Category | Location | Impact |
|---|---|---|---|---|
| R1 | Low | regression / performance | `tiktok_flow.py:547-562` | The F1 retry condition compares `reservation < per_slide_cap` (75 MB), while the download cap is `min(reservation, 50 MB)`. For a >50 MB video slide whose reservation grew from, say, 60 to 75, the retry cannot succeed: it re-requests the slide. With a truthful `Content-Length` this is one futile request; without it, a second partial 50 MB download (harness `[50, 50]`). With several such slides the extra traffic can approach a gigabyte per post, undoing F12's intent. Fix: compare effective caps (`min(reservation, 50 MB)` vs `min(per_slide_cap, 50 MB)`) and skip when the effective cap is already at the ceiling; add a test. |
| R2 | Low | bug (F11 remaining) | `bot.py:341-371` | `_normalize_tikwm_base_url` accepts `host:99999` / `host:abc`; the middleware's `parsed.port` raises, so the shared session still breaks with `ValueError: Invalid proxy base URL` — the exact failure F11 was meant to remove. Validate the port (and every property the middleware reads) at import and at runtime; test it. |
| R3 | Low | bug (F11 fallback) | `bot.py:398-409` | If `TIKWM_API_BASE_URL` is invalid at import it is dropped to `""`, and `_tikwm_proxy_candidates` returns `[""]`, ignoring valid `TIKWM_API_BASE_URL_FALLBACKS`. The bot silently goes direct (blocked from HF) instead of using the backup; the docs promise fallbacks are tried. Distinguish "unset" from "invalid" and use the first valid fallback; test invalid-primary + valid-fallback. |
| R4 | Low | bug (N4 cache) | `lumen/tiktok.py:970-974` | A 404/410 page returns `None` without a cooldown, and `_fetch_dsp_track_metadata` then caches `None` for the **sound id**. A different video using the same sound is refused from the cache (0 requests, harness), so its exact title/artist/cover are lost until eviction/restart. Only cache `None` for a valid hydration page with no DSP id (original sound); signal the "missing content" state from `_tiktok_dsp_song_id`. |
| R5 | Low | UX regression (N1) | `tiktok_flow.py:83-92` | On `stop`, `_abort_tiktok_stage` only stops the ticker and returns; the status bubble remains frozen with the last "downloading" phrase (harness: `deleted=False, edits=[]`). Delete it or edit it to a stopped text, and test the cleanup. |
| R6 | **Medium** | bug (N2 remaining) | `tiktok_flow.py:818-824`, `:370-388`; `docs/INVARIANTS.md:25` | A timed-out/disconnected **video** or **audio** upload returns `_TG_UNKNOWN`, which the code treats as success: no error, no next-quality fallback, status deleted. The size-derived timeout reduces but does not remove the trigger (slow uplink, 180 s cap, proxy drop). The invariant's "not reported as delivered" is false for these two paths. Surface a distinct "delivery not confirmed" outcome (never re-send), or classify a provably aborted upload as definite; add video/audio tests. |
| R7 | Low | behavior/doc (F2) | `transport_calls.py:547-560`; `bot.py:1687` | A persistent 429 with `retries>=2` now makes 2 attempts, not N+1 (the flood branch breaks after the second 429). No production caller uses >1, but the test comment "configured retries still apply" is misleading; the test only covers `retries=1`. The new global 429 retry also contradicts the profile comment "retrying on flood control only worsens the penalty". Decide and document the rule; add a `retries=2` test or restrict the extra attempt to `retries==0`. |
| R8 | Low | test quality | `tests/test_bot_tiktok.py` | The N3 test is source-order only and passes while the optimization does nothing; no behavioral N3 test. Missing tests: N2 video/audio unknown; F1 retry success and >50 MB futility; F11 bad port and invalid primary + fallback; N4 per-sound cache; N1 status cleanup and in-flight deadline. The F1 test patches the removed `lumen_tiktok_flow.TIKTOK_DOWNLOAD_MAX_BYTES` with `raising=False` (dead line). The F12 test does not exercise the pre-probe branch (the cap prevents >50 MB). F6 has no real-concurrency assertion. |
| R9 | Low | docs | `docs/ENVIRONMENT.md:30`; `bot.py:382` | "Bare HTTPS origin" is inaccurate: a path base is accepted and is what the README configures; an invalid port is not actually dropped; the `_normalize` docstring's "runtime assignment cannot break the shared session" is false for a bad port. Align wording with the validated shape. |

## 4. Test-quality review

**What is good.** The F2, F3, F4, F7, F9, N4 (404/403) and F1 (6/6) tests fail on the old code
and exercise behavior, not mocks of the fix. The transport tri-state tests were not weakened: the
old `is None` assertions for downloads were replaced by stronger `reason` checks, and the transport
diff is additive. The full suite passes.

**Gaps that matter.**

1. **N3 has no behavioral test.** The source-order check (`test_music_releases_download_buffer_after_temp_write`,
   `tests/test_bot_tiktok.py:3314`) passes although the alias keeps both buffers alive. A
   finalizer/refcount or `tracemalloc` test should pin the actual release, or the implementation
   should switch to `FSInputFile`.
2. **N2 is tested only for slideshows.** No test drives `_send_tiktok_single_video` or
   `_send_tiktok_music` with `_TG_UNKNOWN`; those are precisely the paths still wrong (R6).
3. **F1 retry is untested.** No test covers a retry that *succeeds* after a larger reservation, and
   none covers the >50 MB futile second attempt (R1). The test's flow-attribute patch is dead.
4. **F11 edges are untested.** No bad-port case, no invalid-primary-with-valid-fallback case, and
   the "bare HTTPS origin" doc claim is not checked.
5. **N4 cache is untested.** The 404 test calls `_tiktok_dsp_song_id` directly; it does not assert
   that a later video with the same sound still fetches (R4).
6. **N1 tests do not check status cleanup** and do not cover a stop/deadline during a download or
   send; the test names overclaim ("stops before network" while the status message is still sent).
7. **F12's pre-probe branch is not exercised**; the cap prevents >50 MB downloads, so the test
   only proves the cap. Either test the branch with a fake that ignores the cap or remove the branch.
8. **F2 equivalence for `retries>=2` is untested** (R7).
9. **F6 is a docs-only fix**; the audit's suggested real-concurrency assertion was not added.

## 5. Rejected false positives

| Candidate | Why rejected |
|---|---|
| F1's `_budget_cond` wait while holding the media slot deadlocks/starves | Reservations are now taken only after the slot; at most 2 can exist, both held by downloading tasks; the other holder completes and notifies. A second retrying slide has already released its reservation, so `_reserved == 0` and it does not wait on itself. |
| `_DownloadResult` breaks callers | It is a `bytes` subclass; the only callers are TikTok orchestration and tests; `bool`, `len`, `BufferedInputFile` and `isinstance(bytes)` behave as before. |
| `_download_reason(None) == "empty"` is wrong for old fakes | The real helper never returns `None`; the fallback preserves the old fake behavior (no_media) and no production path is affected. |
| F3 mixed-reason precedence (too_big wins over transient) | This matches the old `hit_size_limit` behavior; no regression. A same-post transient + declared-oversize case can still say "too big", but that is a pre-existing UX choice. |
| F2's global 429 retry for profile/streaming (`retries=0`) | 429 proves the request was not accepted; one wait+retry is safe for idempotent calls. The stale `bot.py:1687` comment is R7, not a product failure. |
| F2 `retries>=2` attempt reduction | No production caller uses `retries>1`; the flood behavior is the intended new rule. Low-risk note only (R7). |
| N1 sends the status message after an expired deadline | The status is the only way to tell the user; the meaningful claim is "no TikTok network work", which the gate enforces before the session/fetch. |
| F12's `capped_video` set is dead in production | The 50 MB download cap prevents >50 MB bodies; the set is a defensive backstop for fakes/future caps and does not harm. |
| N4 403 still arms the cooldown | Intended anti-bot behavior; only 404/410 are content-specific. |
| F11 accepts a path in the base | Required: the README/Operations base is `https://host/fetch/www.tikwm.com`. The doc wording is R9, not the code. |
| F11 accepts an IPv6/private host | Operator configuration, not a crash; the proxy allowlist is server-side. |
| F7 throttle delays cache hits | Cache hits return before `_dsp_throttle`; only real network calls are spaced. |
| F5 semaphore ordering inversion | The media slot is released before the probe semaphore is taken (music) or never held (slideshow probes); no lock cycle. |
| The test helper `_set_slideshow_budget` / `test_hub_ratchet.py` reference | The file exists; the helper is required by the ratchet. |
| N2's 180 s timeout cap is too high | It bounds the per-chat lock and is documented; the remaining problem is the unknown mapping (R6), not the cap. |

## 6. Required corrections and verdict

**Verdict: BLOCK.** The green suite does not make the claims true: N2 remains a Medium silent-loss
path, N3 is not implemented, and five findings are partial.

Ordered corrections for the next implementation round:

1. **R6 / N2:** handle `_TG_UNKNOWN` for the single video and music paths. Do not re-send; surface
   a distinct "delivery not confirmed; check the chat before retrying" outcome (or classify a
   provably aborted body as definite and use the next quality). Make `docs/INVARIANTS.md:25` true
   for all three media paths. Tests: video unknown (no second quality, no success), audio unknown.
2. **N3:** release the original track buffer before allocating the tagged one (clear the
   `tagged_music_bytes` alias, not only `music_bytes`), or send from the temp file with
   `FSInputFile`. Add a behavioral test that observes the release (finalizer/refcount/`tracemalloc`),
   not a source-order check.
3. **N1:** (a) on `stop`, delete or edit the status bubble; (b) check the deadline before each
   send and clip the size-derived send timeout (up to 180 s) to the remaining message budget;
   (c) ideally pass the remaining budget into `_resolve_tiktok_short`, `_fetch_tikwm_media_data`
   and `_download_url_bin`, or wrap each stage in a deadline; (d) tests for a stop/deadline during
   a download and for status cleanup.
4. **F1 / R1:** retry only when the **effective** cap can grow
   (`min(reservation, 50 MB) < min(per_slide_cap, 50 MB)` and the post budget can grow); never
   re-download a slide already at the 50 MB ceiling. Tests: >50 MB video slide → one attempt;
   successful retry after a larger reservation.
5. **F11 / R2–R3, R9:** validate the port (and every middleware-read property) in
   `_normalize_tikwm_base_url`; if the primary is invalid but a fallback is valid, use the
   fallback instead of `[""]`; distinguish unset from invalid. Correct the docs/warning wording
   (path allowed, port rejected, fallbacks used). Tests: bad port survives the shared session,
   invalid primary + valid fallback is used.
6. **N4 / R4:** do not cache `None` for a sound when the DSP page was 404/410; only cache for a
   valid hydration page without a DSP id. Signal the page state from `_tiktok_dsp_song_id`.
   Test: 404 for video 1, then video 2 with the same sound id and a valid page fetches and resolves.
7. **R7:** decide whether a persistent 429 with `retries>=2` should honor the configured retries;
   align the test comment and the `bot.py:1687` profile comment with the chosen rule; add a
   `retries=2` test.
8. **Tests/docs:** add the missing N2/F1/F11/N4/N1 behavioral tests; remove the dead
   `lumen_tiktok_flow.TIKTOK_DOWNLOAD_MAX_BYTES` patch; exercise or remove the F12 pre-probe
   branch; add the real-concurrency F6 assertion; document that
   `TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY` now also caps music subprocesses.

After these corrections, re-run the targeted and full suites and the N3/F1/N2/N4/F11 harnesses.
The owner-only live checks (real upload throughput against the derived timeout, Telegram flood
behavior, photo-post DSP responses, wmplay delivery) remain outside this review.
