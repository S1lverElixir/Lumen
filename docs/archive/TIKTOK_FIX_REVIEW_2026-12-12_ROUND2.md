# TikTok Fixes — Adversarial Review, Round 2 (2026-12-12)

Read-only review of implementation round 2 for the 17 findings in the TikTok audit. No product
code, tests, config or protected file was edited; no commit was made. The only repository artifact
is this report (round 1 is preserved in `docs/archive/TIKTOK_FIX_REVIEW_2026-12-12.md`).

Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`).
Runtime: `C:/Dev/lumen/.venv/Scripts/python.exe`. No live network, no `.env`, bot not started.

## 1. Scope, method and diff inventory

### 1.1 Method

1. Read the full cumulative uncommitted diff (`git diff`), then the complete changed modules,
   every changed call site and the new tests.
2. Tried to falsify each round-1 correction R1–R9 and each previously partial finding, then did a
   fresh pass over the new code (FSInputFile lifecycle, message-budget clipping, stop handling,
   DSP tuple API, TikWM import-time validation, lang key structure).
3. Safe local harnesses outside the repository drove the real functions with fakes: the R1
   reservation edge, the N3 temporary-file/retry/fallback lifecycle, the N2 slideshow unknown
   text, and the new language key. No live network, `.env` hidden, conftest-equivalent env stubs.
4. Re-ran the targeted suites and the full suite (section 1.3).

### 1.2 Diff inventory (13 modified files; 3 untracked docs are inputs + this report)

| File | Change | Scope check |
|---|---|---|
| `bot.py` (+104) | F11 port/fallback validation; F6/F10 comments; profile comment | Authorized F11/F10 |
| `lumen/tiktok.py` (+110) | F3 result; F7 throttle; N4 page-state tuple and negative-cache rule | Within findings |
| `lumen/tiktok_flow.py` (+357) | F1/F3/F4/F5/F9/F12; N1 budget/stop; N2 unconfirmed; N3 FSInputFile | Within findings |
| `lumen/transport_calls.py` (+29) | F2/R7 429 handling | Authorized transport |
| `lumen/lang.py` (+40) | `tiktok_delivery_unconfirmed` in 25 packs | Required by R6; no other key |
| `lumen/system_prompt.py` (2) | N5 watermark phrase only | Exactly the authorized line |
| `lumen/message_core.py` (4) | F10 comment | No behavior |
| `docs/ENVIRONMENT.md`, `docs/INVARIANTS.md`, `docs/PIPELINES.md` | F2/F6/F11/N1/N2/N3/R9 docs | Within findings |
| `tests/conftest.py` (+3) | DSP throttle reset | Correct |
| `tests/test_bot_tiktok.py` (+1373), `tests/test_bot_transport.py` (+90) | Regression tests | Section 4 |

No Dockerfile, `.github/*`, `lumen/security.py`, `lumen/router_config.py`, `opencode.json` or
`.dockerignore` edit; no new dependency. The `system_prompt.py` diff is still only the N5 phrase.
No reflow or unrelated behavior change was found beyond the effects listed in section 3.

### 1.3 Verification actually run

| Check | Result |
|---|---|
| `pytest tests/test_bot_tiktok.py tests/test_bot_transport.py tests/test_audit_fixes_30_11.py -q` | **462 passed**, 42.86 s |
| `pytest -q` (full suite) | **3483 passed, 2 skipped**, 222.65 s |
| `pyflakes` on all changed Python modules | **rc=0** |
| R1 harness (budget 115; slides 5 and 60; video cap 50) | caps `[40, 50]` → two attempts (see NF3) |
| R1 harness (budget 135; the round-1 regression case) | caps `[50]` → one attempt (fix effective) |
| N3 harness (no-thumbnail retry) | both sends saw the same temp file; `path_exists_after=False` |
| N3 harness (tagging OSError) | one `BufferedInputFile` send of the original bytes |
| N2 slideshow harness (`_TG_UNKNOWN`) | `RuntimeError: ... not confirmed` → generic error (NF1) |
| Language key | 25/25 languages resolve `tiktok_delivery_unconfirmed`; core set matches `_PROFILE_CORE` |

Limits: no live TikTok/TikWM/Telegram calls. The real upload-throughput and photo-post DSP
responses remain owner-only checks. Scaled byte sizes are linear thresholds.

## 2. Per-finding and correction verdicts

**Findings: 14 FIXED · 3 PARTIAL (F1, N1, N2) · 0 NOT FIXED · 0 REGRESSED.**
**Corrections R1–R9: 6 FIXED · 3 PARTIAL (R1, R6, R8) · 0 NOT FIXED.**

| Finding | Verdict | Evidence |
|---|---|---|
| F1 | **PARTIAL** | Reservation after the media slot fixes the original starvation (`tiktok_flow.py:578-601`); the retry now compares effective caps (`:602-625`). The round-1 "60→75" case is fixed (harness `[50]`), but a >50 MB slide whose first cap is below 50 (budget 115) is still attempted twice (`[40,50]`); the added ceiling test does not reproduce this or the actual regression. See R1/NF3. |
| F2 | **FIXED** | 429 with `retries=0` waits once and retries (`transport_calls.py:547-560`); configured retries keep N+1 (`:624-630`). Tests: zero-retry success/cap, retries=1/2. R7 fixed. |
| F3 | **FIXED** | Typed `_DownloadResult` (`tiktok.py:475-566`) and reason mapping (`tiktok_flow.py:838-904`); tests for too_big/transient/empty. |
| F4 | **FIXED** | Canonical short-circuit before resolution (`tiktok_flow.py:925-934`); tests. |
| F5 | **FIXED** | Cover resize and audio probe under the probe semaphore (`tiktok_flow.py:349-354`, `:384-385`); concurrency test. |
| F6 | **FIXED** | Docs/comment state `min(8, 2)=2`; real-slot concurrency test added (`tests/test_bot_tiktok.py:4149`). |
| F7 | **FIXED** | One page fetch on valid hydration (`tiktok.py:895-913`); DSP/iTunes throttle (`:797-820`, `:924-925`); tests. |
| F8 | **FIXED** | Dead `TelegramEntityTooLarge` branch/import removed (`tiktok_flow.py:970-990`). |
| F9 | **FIXED** | Cap read through `lumen_tiktok` (`tiktok_flow.py:556-560`, `:585`); test observes the patched value. |
| F10 | **FIXED** | Both comments now match code/docs. |
| F11 | **FIXED** | Port/host properties validated at import and runtime (`bot.py:341-371`); invalid primary keeps valid fallbacks (`:398-430`); docs match (path allowed, bad port rejected). Tests for bad port, fallback, shared session. |
| F12 | **FIXED** | Slide download capped at `min(reservation, 50 MB)`; pre-probe skip (`tiktok_flow.py:596-600`, `:646-666`); fake-lying test. |
| N1 | **PARTIAL** | Stage gates and status cleanup work (`:88-99`, `:714`, `:750`, `:806`; stop test deletes the bubble); resolution/metadata/downloads are bounded (`:120-126`, `:595`, `:622`, `:825`, `:930`, `:951`); sends are clipped. Residual: the 0.5 s floor (`:107`) breaks strict clipping below 0.5 s; the probe/tagging stage is not bounded by the message budget; the status is sent before the first gate. See R5/NF2. |
| N2 | **PARTIAL** | Single-video and audio unknown now surface `tiktok_delivery_unconfirmed`, never re-send, never report success (`:415-419`, `:439-441`, `:882-887`); tests for both. The slideshow unknown still raises a generic `RuntimeError` (`:743`, `:760`), so `handle_tiktok` shows `tiktok_generic_fail`, while `docs/INVARIANTS.md:25` says all three media paths answer the dedicated text. See R6/NF1. |
| N3 | **FIXED** | Tagged MP3 is uploaded with `FSInputFile` from a temp dir that lives through both sends and is cleaned in `finally` (`:368-446`); the download buffer is released before the upload (`:386-389`); tagging failure falls back to the original bytes (`:393-396`). Harness verified retry/file/cleanup/fallback; behavioral test added (`tests/test_bot_tiktok.py:3827`). Lifecycle tests are still missing (R8). |
| N4 | **FIXED** | `_tiktok_dsp_song_id` returns `(id, page_state)`; only `_DSP_PAGE_OK` caches `None` for the sound (`tiktok.py:858-914`, `:984-990`); 404 no longer poisons the sound; same-sound test (`tests/test_bot_tiktok.py:4215`). |
| N5 | **FIXED** | Prompt phrase only; test checks it. |

| Correction | Verdict | Evidence |
|---|---|---|
| R1 | **PARTIAL** | The "60→75" futile retry is gone (harness `[50]`), but a >50 MB slide with first cap 40 is still attempted twice (`[40,50]`); the new ceiling test (`tests/test_bot_tiktok.py:4070`) uses a maximum reservation and passes on round 1, so it is not a fail-before test for R1. |
| R2 | **FIXED** | Invalid ports rejected (`bot.py:363-371`); bad-port shared-session test passes. |
| R3 | **FIXED** | Invalid primary + valid fallback returns the fallback (`bot.py:398-430`); tests. |
| R4 | **FIXED** | 404 no longer caches the sound; same-sound test passes. |
| R5 | **FIXED** | `/stop` deletes the status bubble (`tiktok_flow.py:92-96`); test asserts `deleted is True`. |
| R6 | **PARTIAL** | Video/audio fixed; the slideshow path still shows a generic failure and `docs/INVARIANTS.md:25` overclaims the dedicated text for all three. |
| R7 | **FIXED** | The 429 extra attempt is limited to `retries==0` (`transport_calls.py:547-560`); retries=2 gets 3 attempts (`tests/test_bot_transport.py:923`); profile comment updated. |
| R8 | **PARTIAL** | Most missing tests added (N2 video/audio, N3 behavioral, F1 retry, F11 port/fallback, N4 same-sound, N1 status/deadline, F12 pre-probe, F6 concurrency, docs music cap); the dead flow patch is gone. Still missing: N3 temp lifecycle/tag-failure; the R1 test is not fail-before; the old source-order N3 test remains; no test for the 0.5 s clipping floor; the 429 "only definite non-delivery" wording is inaccurate. |
| R9 | **FIXED** | F11 docs match the validated shape (path kept, port rejected, fallback used). |

## 3. New findings

| ID | Severity | Category | Location | Impact |
|---|---|---|---|---|
| NF1 | **Medium** | bug / UX (N2 residual) | `lumen/tiktok_flow.py:743`, `:760`; `docs/INVARIANTS.md:25` | A slideshow upload whose result is unknown raises a generic `RuntimeError`; `handle_tiktok` shows `tiktok_generic_fail` ("Couldn't download … retry"). The group/slide may already have been delivered, and the text invites a retry, which can duplicate a large slideshow. This is the path where unknown is most likely (media groups up to 100+ MB), yet it is the only one not using `tiktok_delivery_unconfirmed`; the invariant claims otherwise. Fix: raise `TikTokUserFacingError(tiktok_delivery_unconfirmed)` from both slideshow unknown sites (keeping the no-resend rule) and update `tests/test_bot_tiktok.py:3585`; or narrow the invariant with owner approval. |
| NF2 | Low | robustness (N1 residual) | `lumen/tiktok_flow.py:107`; `:368-396`; `:925-951`; `handle_tiktok` status start | The send timeout floor `max(0.5, remaining)` allows a send to run up to 0.5 s past the message budget; the probe/tagging stage (up to 15 s + 15 s) is not clipped to the remaining budget, so the chat lock can be held after the deadline; the status message is sent before the first deadline gate (network work after an expired deadline). Fix: abort when the remaining budget is below a small epsilon, clip or gate the probe/tagging, and decide/document the status-send exception. |
| NF3 | Low | behavior / test gap (R1 residual) | `lumen/tiktok_flow.py:602-625`; `tests/test_bot_tiktok.py:4070` | The effective-cap retry still attempts a >50 MB slide twice when the first reservation is below 50 MB (`[40,50]`, harness). The second attempt can be necessary to distinguish 45 MB from 60 MB, but the requirement "a >50 MB slide is attempted once" is not met in that case. The added test only covers the maximum-reservation case and would pass on round 1. Fix: use the observed `Content-Length`/a "hit the 50 MB ceiling" reason to skip, or amend the requirement and add the budget-115 test. |
| NF4 | Low | tests / docs | `tests/test_bot_tiktok.py:3314`, `:4070`; `docs/INVARIANTS.md:24` | The old source-order N3 test remains (the behavioral test is the real one); the R1 test is not fail-before; N3 temp-lifecycle/tag-failure tests are absent; the invariant "A 429 … is the only error treated as definite non-delivery" is inaccurate (client errors are definite non-delivery too). |

## 4. Test-quality review

**Good.** The new tests for N2 video/audio, N3 release, N1 status/deadline/metadata/send clipping,
F11 port/fallback, N4 same-sound, F12 pre-probe and F6 concurrency fail on the round-1 code and
exercise behavior. The transport tri-state tests were not weakened; the F2 retries=2 test now pins
the R7 rule. The full suite passes.

**Gaps.**
1. N3 has the behavioral release test, but no test that the temp file lives through the no-thumbnail
   retry, is removed afterwards, and that a tagging failure sends the original `BufferedInputFile`.
   My harness verified all three, but the suite does not pin them.
2. The R1 ceiling test (`:4070`) uses a maximum reservation; it passes on round 1. Add the
   budget-135 / 60 MB case (one attempt) and decide whether the budget-115 case is accepted.
3. The old source-order N3 test (`:3314`) is redundant and gives a false sense of coverage; remove
   it or replace it with the behavioral test (keep one).
4. No test for the 0.5 s send-timeout floor; no test for a deadline expiring during the probe/tagging
   stage; no test that the status send after an already-expired deadline is accepted/documented.
5. The `docs/INVARIANTS.md:24` 429 sentence is imprecise; update it to "the only definite
   non-delivery given an extra attempt".

## 5. Rejected false positives

| Candidate | Why rejected |
|---|---|
| FSInputFile temp-file lifecycle is broken | Harness: both the thumbnail attempt and the no-thumbnail retry saw the same existing file; `cleanup()` removed it (`path_exists_after=False`); a tagging `OSError` fell back to one `BufferedInputFile` send. The code holds the `TemporaryDirectory` until the send `finally`; no leak. |
| N3 still keeps two buffers | The download buffer is set to `None` after the `FSInputFile` is created (`:386-389`); the behavioral test observes the release before the send. `_read_file_sync` is no longer used for the track (only for the cover thumbnail). |
| N4 tuple change breaks callers | All callers/tests were updated; the full suite passes; the 404/no-cache test passes. |
| F11 still lets a bad base break the session | Ports, hostname, credentials, query, fragment and scheme are validated (`bot.py:341-371`); bad-port and invalid-primary tests pass. |
| R7 still reduces retries | The flood branch is `retries == 0` only; the retries=2 test gets 3 attempts with Retry-After spacing. |
| N2 audio-after-video is incoherent | The video unknown raises before music; a separately unconfirmed audio replies once and returns; no re-send; tests cover both. |
| N1 /stop still leaves a bubble | The stop path deletes the status (`:92-96`); the test asserts deletion. |
| N1 sends after a stop/deadline | `_check_tiktok_send` runs immediately before every upload and raises; `_await_with_message_budget` bounds the in-flight network stages. The residual floor/probe is NF2, not a send after an explicit abort. |
| F1 retry double-counts the budget | The first reservation is released with empty data before the retry; the retry reserves and releases actual bytes; no double count. |
| The R1 budget-115 second attempt is a duplicate delivery | The second attempt is a download, not a send; if it still exceeds the 50 MB cap, it is skipped and the post reports the skip. It is a wasted partial download (NF3), not a duplicate. |
| F2 `note_success()` on a 429 with retries>=1 | A 429 is a valid API response from a healthy proxy; resetting the breaker is correct. The retry count is preserved. |
| The status message after an expired deadline | It is the user-facing error channel; the test asserts the generic error is shown. Accepted as a documented exception (NF2 notes the invariant wording). |
| `_read_file_sync` is dead | Still used by `_fit_audio_thumbnail` for the cover. |
| `tiktok_delivery_unconfirmed` missing a language | All 25 `SUPPORTED_LANGS` resolve; the core set matches `_PROFILE_CORE`. |

## 6. Verdict and remaining corrections

**Verdict: BLOCK** (narrow). The serious round-1 items are fixed: the budget starvation, the
single-video/audio unknown path, the N3 memory copy, the N4 negative cache, the F11 port/fallback
and the R7 retry rule all verified. What remains is one user-facing inconsistency plus bounded
low-risk residuals.

Required before PASS:

1. **NF1 / R6 (blocking):** in `_try_send_tiktok_slideshow`, replace both unknown-outcome
   `RuntimeError` raises (`lumen/tiktok_flow.py:743`, `:760`) with
   `TikTokUserFacingError(_t(chat_id, "tiktok_delivery_unconfirmed"))` (still no re-send), or
   narrow `docs/INVARIANTS.md:25` with owner approval. Update
   `test_slideshow_slow_send_is_not_reported_as_delivered` to assert the dedicated text.
2. **R1 / NF3 (required decision):** either skip the second attempt when the observed size exceeds
   the 50 MB ceiling (return the observed `Content-Length`/a ceiling-hit reason from
   `_download_url_bin`), or explicitly accept the bounded second attempt and amend the requirement;
   add the budget-135/60 MB test (one attempt) and, if accepted, the budget-115 test.
3. **N1 / NF2 (low, required):** remove the 0.5 s floor (abort below a small threshold) and clip or
   gate the probe/tagging stage to the remaining budget; add a test for a <0.5 s remainder and a
   deadline during tagging.
4. **R8 (tests/docs, low):** add N3 temp-lifecycle/tag-failure tests; remove or replace the old
   source-order test; test the 0.5 s floor; correct the 429 "only definite non-delivery" sentence.

If the owner accepts the generic slideshow error as-is, item 1 reduces to the one-line invariant
correction and the verdict can move to PASS with items 2–4 as follow-ups. All target tests and the
full suite are otherwise green; no new protected-file or dependency change was found.
