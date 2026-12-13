# TikTok Fixes — Adversarial Review, Round 3 (2026-12-12)

Read-only review of implementation round 3 for the TikTok audit. No product code, tests, config or
protected file was edited; no commit was made. The only repository artifact is this report (earlier
rounds are preserved).

Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`).
Runtime: `C:/Dev/lumen/.venv/Scripts/python.exe`. No live network, no `.env`, bot not started.

## 1. Method and diff inventory

### 1.1 Method

1. Read the cumulative uncommitted diff and every round-3 hunk in context: NF1 slideshow unknown,
   NF3 `size_hint`, NF2 send/tagging bounds, NF4 tests/docs, plus the whole change set for scope
   creep and regressions.
2. Tried to falsify each correction and each of the 17 findings; then a fresh pass over the new
   code (thread cancellation, temp-dir lifetime, DSP tuple, lang key structure, F1 accounting).
3. Ran a safe local harness for the one behavior the tests do not fully cover: a deadline that
   expires during MP3 tagging (uncancellable `asyncio.to_thread`), including the temp-dir
   lifetime and the worker's exception.
4. Re-ran the targeted and full suites independently (section 1.3).

### 1.2 Diff inventory (13 modified files; 4 untracked docs are inputs + reports)

| File | Round-3 change | Scope check |
|---|---|---|
| `lumen/tiktok.py` (+121) | `_DownloadResult.size_hint`; N4 page-state tuple (round 2); F3/F7 | Within findings |
| `lumen/tiktok_flow.py` (+402) | NF1 dedicated slideshow text; NF3 size-hint skip; NF2 epsilon/exact clip/tagging bounds; NS3 FSInputFile | Within findings |
| `lumen/transport_calls.py` (+29) | F2/R7 429 rule | Authorized transport |
| `lumen/lang.py` (+40) | `tiktok_delivery_unconfirmed` in 25 packs | Required by R6 |
| `lumen/system_prompt.py` (2) | N5 watermark phrase only | Exactly the authorized line |
| `bot.py` (+104) | F11 validation/fallback; F6/F10/profile comments | Within findings |
| `lumen/message_core.py` (4) | F10 comment | No behavior |
| `docs/ENVIRONMENT.md`, `docs/INVARIANTS.md`, `docs/PIPELINES.md` | F2/F6/F11/N1/N2/N3/R9/NF docs | Within findings |
| `tests/conftest.py` (+3) | DSP throttle reset | Correct |
| `tests/test_bot_tiktok.py` (+1744), `tests/test_bot_transport.py` (+90) | Tests | Section 4 |

No Dockerfile, `.github/*`, `lumen/security.py`, `lumen/router_config.py`, `opencode.json` or
`.dockerignore` edit; no new dependency. The `system_prompt.py` diff is still only the N5 phrase.

### 1.3 Verification actually run

| Check | Result |
|---|---|
| `pytest tests/test_bot_tiktok.py tests/test_bot_transport.py tests/test_audit_fixes_30_11.py -q` | **471 passed**, 40.57 s |
| `pytest -q` (full suite) | **3492 passed, 2 skipped**, 210.43 s |
| `pyflakes` on all changed Python modules | **rc=0** |
| Tagging-deadline harness (0.1 s budget, 0.5 s tag) | flow returned inside the budget, no send; the worker ran on and hit `FileNotFoundError` after the temp dir was finalized (see NF2 residual) |
| R1 declared-size harness | known 60-unit slide with budget 115 → one attempt at the 50 ceiling |
| R1 unknown-size harness | one retry `[40,50]`, as documented/accepted |
| NF1 slideshow unknown | dedicated `TikTokUserFacingError`, one attempt, no re-send |
| Language key | 25/25 `SUPPORTED_LANGS` resolve `tiktok_delivery_unconfirmed` |

Limits: no live TikTok/TikWM/Telegram calls; real upload throughput and photo-post DSP responses
remain owner-only checks. Scaled byte thresholds are linear.

## 2. Verdicts: NF1–NF4, R1–R9 and all 17 findings

**Findings: 17 FIXED · 0 PARTIAL · 0 NOT FIXED · 0 REGRESSED.**
**Corrections R1–R9: 9 FIXED.**
**Round-2 corrections: NF1 FIXED · NF2 PARTIAL (Low) · NF3 FIXED · NF4 FIXED.**

| ID | Verdict | Evidence |
|---|---|---|
| F1 | FIXED | Reservation after the media slot; effective-cap retry; `size_hint` skip (`tiktok_flow.py:602-665`). Budget-135/115 and unknown-size tests. |
| F2 | FIXED | 429 extra attempt only for `retries=0` (`transport_calls.py:547-560`); retries=2 test. |
| F3 | FIXED | Typed `_DownloadResult` and reason mapping (`tiktok.py:475-566`; `tiktok_flow.py:838-904`). |
| F4 | FIXED | Canonical short-circuit (`tiktok_flow.py:965-980`). |
| F5 | FIXED | Music cover/probe under the probe semaphore. |
| F6 | FIXED | Docs/comment and real-slot concurrency test. |
| F7 | FIXED | One DSP fetch; throttle. |
| F8 | FIXED | Dead 413 branch removed. |
| F9 | FIXED | Cap read through `lumen_tiktok`; test. |
| F10 | FIXED | Comments match code/docs. |
| F11 | FIXED | Port/host validation; invalid primary uses a valid fallback; docs; tests. |
| F12 | FIXED | 50 MB slide cap; pre-probe skip; lying-fake test. |
| N1 | FIXED | Deadline/stop gates, exact send clip, epsilon abort, network stages bounded; `/stop` deletes the bubble; status-send exception documented (`docs/INVARIANTS.md:26`). The residual tagging-thread issue is recorded under NF2, not as an unfixed N1 root cause. |
| N2 | FIXED | Single video, audio and **both slideshow sites** use `tiktok_delivery_unconfirmed`, never re-send (`tiktok_flow.py:778-783`, `:799-803`, `:926`, `:449`, `:471`); end-to-end single-slide test; invariant true for all three paths. |
| N3 | FIXED | FSInputFile from a temp dir; buffer released; retry uses the same file; cleanup; tagging fallback; lifecycle/fallback tests (`tests/test_bot_tiktok.py:4556`, `:4608`). |
| N4 | FIXED | Page-state tuple; only `_DSP_PAGE_OK` caches the sound; same-sound test. |
| N5 | FIXED | Prompt phrase only; test. |
| NF1 | FIXED | Both slideshow unknown sites now raise the dedicated text; end-to-end test; no re-send; invariant true. |
| NF2 | **PARTIAL** | The 0.5 s floor is gone and the clip is exact (`:106-113`); epsilon abort (`:103`, `:116-131`); cover/resize/tag/probe waits are wrapped (`:359`, `:374`, `:402`, `:410`); tests for <0.5 s and deadline-during-tagging. Residual: `asyncio.wait_for` cannot cancel the `to_thread` tagging worker; on timeout the handler returns and the `TemporaryDirectory` is finalized **while the worker may still be writing/tagging**. The harness observed the worker hitting `FileNotFoundError` after cleanup; on Windows the cleanup can fail and leak the temp dir, and the worker's exception is unobserved. See section 3. |
| NF3 | FIXED | `size_hint` from Content-Length/observed bytes (`tiktok.py:547-566`); retry skipped when it exceeds 50 MB (`tiktok_flow.py:633-645`); budget-115/135 tests and the accepted unknown-size retry test. |
| NF4 | FIXED | Temp-file retry/cleanup and tagging-fallback tests; obsolete source-order test removed; 429 wording now "the only definite non-delivery that gets an extra attempt", with client errors/timeouts explicit (`docs/INVARIANTS.md:24`). |
| R1–R9 | FIXED | R1 effective cap/size hint; R2 ports; R3 invalid-primary fallback; R4 negative cache; R5 status cleanup; R6 slideshow text; R7 retries==0 rule; R8 tests/docs; R9 TikWM docs. |

## 3. New findings

| ID | Severity | Category | Location | Impact |
|---|---|---|---|---|
| NF2-R | Low | resource / cancellation | `lumen/tiktok_flow.py:399-420`, `:475-477`; test `tests/test_bot_tiktok.py:4506` | The tagging stage is bounded with `asyncio.wait_for(asyncio.to_thread(...))`, but a thread cannot be cancelled. When the budget expires, the handler returns (good), yet the worker keeps writing/tagging; `tmp_dir_ctx` goes out of scope and its finalizer removes the directory under the worker (harness: `FileNotFoundError` in the worker). On Windows the finalizer can fail and leave the temp dir/partial MP3; the worker's exception is never observed. This is the exact "tagging task must not leak or remain unnoticed" check from NF2. Fix: do not `wait_for` an uncancellable thread — check the deadline before starting, let it finish (or use a cancellable process), and clean the temp dir from a done callback that also logs the worker's exception; add a test that the temp dir survives the worker and the exception is handled. |
| NF2-D | Low | test / docs | `tests/test_bot_tiktok.py:4313`, `:4506`; `docs/INVARIANTS.md:26` | The media-group unknown site has no end-to-end test (only the single-slide site); the deadline-during-tagging test asserts the flow return and no send but not the worker/temp-dir aftermath; `_await_with_message_budget` still floors a stage at 0.05 s; the unconfirmed reply after an upload timeout is network work after the deadline but the invariant only documents the initial status bubble. |

## 4. Test-quality review

**Good.** The round-3 tests are behavioral and fail on the earlier code:
- NF1: both the slideshow entry point (`:4268`) and `handle_tiktok` (`:4313`) assert the dedicated
  text and exactly one send attempt.
- NF3: declared-size (budget 115), budget-135, and unknown-size `[40,50]` tests pin the three
  policies; the declared-size test fails on round-2 code (no `size_hint`).
- NF2: exact clip, epsilon abort, send abort below epsilon, tagging deadline, and the N3
  retry/cleanup/fallback tests (`:4556`, `:4608`).
- R1–R9: bad-port, invalid-primary fallback, same-sound DSP, status deletion, and the 429
  retries=2 test are present. The transport tri-state tests were not weakened.

**Gaps.** The tagging timeout test does not observe the worker/temp-dir outcome (NF2-R); the
media-group unknown path is untested end-to-end (NF2-D); the `_await_with_message_budget` 0.05 s
floor and the unconfirmed-reply-after-deadline exception are undocumented. These are Low and do not
change the user-facing outcome.

## 5. Rejected false positives

| Candidate | Why rejected |
|---|---|
| NF1 still generic | Both slideshow unknown sites raise `TikTokUserFacingError(tiktok_delivery_unconfirmed)` (`:778-783`, `:799-803`); the end-to-end test shows the status text. |
| NF3 retry still futile | With a known/observed size >50 MB the retry is skipped (`size_hint`); with an unknown size one retry is retained and documented, because the squeezed cap may hide a 45 MB slide. |
| N1 sends after expiry | `_check_tiktok_send` / `_tiktok_send_window_closed` gate every upload; the exact clip and the 0.05 epsilon tests pass; the status bubble is the documented error exception. |
| N3 two buffers | FSInputFile reads from the temp file; `music_bytes = None` before the upload; the behavioral test observes the release; lifecycle/fallback tests pass. |
| N4 tuple breaks callers | All callers/tests updated; the same-sound test passes; full suite green. |
| F11 bad fallback/port | Validation covers scheme/host/port/credentials/query/fragment; invalid primary falls back; tests pass. |
| R7 retries reduced | The extra attempt is `retries==0` only; retries=2 gets 3 attempts; docs match. |
| Lang key structure | All 25 languages resolve; the core set matches `_PROFILE_CORE`; no duplicate. |
| F1 budget double count | First reservation releases empty data before the retry; the retry reserves/releases actual bytes. |
| FSInputFile cleanup on normal/retry/fallback | Verified: same file through both sends, removed afterwards, fallback sends the original bytes once. Only the timeout path is NF2-R. |
| Status bubble on /stop | Deleted; test asserts `deleted is True`. |

## 6. Verdict

**PASS.** All 17 original findings and the round-2 corrections NF1/NF3/NF4 are fixed; the full
suite and targeted suite are green; the change set contains no unauthorized file, new dependency or
weakened transport test. The only residual is a **Low, non-blocking** resource/cancellation edge in
the new tagging bound (NF2-R) plus Low test/doc gaps (NF2-D). They do not alter the user-facing
outcome, but should be corrected in a follow-up:

1. **NF2-R:** keep the `TemporaryDirectory` alive until the tagging worker finishes and observe its
   exception (done callback or no `wait_for` on the thread; do not let the finalizer delete the dir
   under the worker). Add a test that the temp file survives a slow tag and the worker's exception
   is handled.
2. **NF2-D:** add an end-to-end media-group unknown test; document or raise the `_await_with_message_budget`
   0.05 s floor and the unconfirmed reply after an upload timeout as accepted error-channel network
   work.

Owner-only live checks remain: real upload throughput against the payload-derived timeout, flood
behavior, photo-post DSP responses, and wmplay delivery.
