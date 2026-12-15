# TikTok Fixes — Final Adversarial Review, Round 4 (2026-12-12)

Read-only review of the two Low residuals from round 3 and confirmation that the whole TikTok
change set still passes. No product code, tests, config or protected file was edited; no commit was
made. The only repository artifact is this report (earlier rounds are preserved).

Worktree: `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` (branch `agent/tiktok-audit`).
Runtime: `C:/Dev/lumen/.venv/Scripts/python.exe`. No live network, no `.env`, bot not started.

## 1. Method and diff delta

Round 4 changes only the MP3-tagging stage and its tests/docs; the rest of the cumulative diff is
unchanged from round 3.

| File | Round-4 delta | Scope check |
|---|---|---|
| `lumen/tiktok_flow.py` | Tagging worker awaited normally (no `wait_for`); send window checked before tagging and again after; temp dir lives through the worker; exception observed; cleanup afterwards (`:399-431`, `:484-486`) | Within NF2-R |
| `tests/test_bot_tiktok.py` | `test_music_slow_tagging_worker_keeps_the_temp_dir_and_is_observed` (`:4596`); `test_music_slow_tagging_failure_is_observed_and_falls_back` (`:4645`); `test_handle_tiktok_unknown_media_group_shows_the_dedicated_text` (`:4684`); obsolete tagging-timeout test removed | Within NF2-R/NF2-D |
| `docs/INVARIANTS.md` | Line 26 documents the 0.05 s stage floor, the non-cancelled tagging worker/temp-dir lifetime, and the accepted error-channel network work (initial status bubble, unconfirmed reply after an upload timeout) | Within NF2-D |

No other source/test/doc file changed in round 4. The whole cumulative diff remains 13 modified
files; no Dockerfile, `.github/*`, `lumen/security.py`, `lumen/router_config.py`, `opencode.json`,
`.dockerignore` or new dependency; `system_prompt.py` is still only the authorized N5 phrase.

## 2. NF2-R / NF2-D verdicts

| ID | Verdict | Evidence |
|---|---|---|
| NF2-R | **FIXED** | `_write_and_tag_mp3_sync` is now awaited with a plain `asyncio.to_thread` (`tiktok_flow.py:410`), not `wait_for`. The send window is checked before starting (`:405-406`) and again after the worker (`:413-415`), so no upload follows a worker that outlived the budget. The `TemporaryDirectory` is created before the worker and outlives it; the worker's `dir_alive` is true (`tests/test_bot_tiktok.py:4596-4643`), and the directory is gone afterwards. A worker `OSError` is awaited, logged as "failed to write embedded tags to MP3", and the original bytes are sent once via `BufferedInputFile` (`tests/test_bot_tiktok.py:4645-4682`). No `FileNotFoundError` race. Both tests fail on the round-3 `wait_for` code (the handler returned at the budget and the finalizer deleted the dir under the worker). |
| NF2-D | **FIXED** | The two-slide end-to-end test (`tests/test_bot_tiktok.py:4684-4726`) drives `send_media_group` to `_TG_UNKNOWN` via a decode failure, asserts the status shows `tiktok_delivery_unconfirmed`, and asserts exactly one attempt — no re-send. `docs/INVARIANTS.md:26` now documents the 0.05 s bounded-stage floor, the non-cancelled tagging worker with its temp-dir lifetime and awaited exception, and the accepted error-channel network work (initial status bubble; unconfirmed reply after an upload timeout). |

## 3. Whole-change regression check

All 17 findings and R1–R9 remain FIXED; no round-4 regression was found.

- F1–F12: unchanged code paths; full suite green. F1 still uses reservation-after-slot, effective
  caps and `size_hint`; no budget double count.
- N1: send clip/epsilon and stage gates unchanged; the tagging stage now intentionally waits for
  its uncancellable worker (documented), and no upload starts after the window closes.
- N2/N3/N4/N5 and NF1/NF3/NF4: unchanged and tested.
- Transport tri-state tests are untouched; the F2 429 rule and DSP tuple callers are unchanged.
- No scope creep, no unauthorized file, no weakened test contract, no new dependency.

## 4. Test quality

The round-4 tests are behavioral and fail on the round-3 code:
- slow tagging keeps a live temp dir, no upload, cleaned afterwards;
- slow tagging failure is observed and falls back to the original bytes;
- media-group unknown is end-to-end with exactly one attempt and the dedicated text.
The full and targeted suites pass; the existing coverage for the other findings is unchanged.

## 5. Rejected false positives

| Candidate | Why rejected |
|---|---|
| External task cancellation during the awaited worker | `/stop` sets a flag rather than cancelling; process shutdown ends the thread with the process. Not a user-facing path; the documented contract covers normal operation. |
| The awaited tagging worker can outlive the message budget | Accepted by NF2-R: a thread cannot be cancelled; the start is gated, the worker is awaited, the temp dir outlives it, and the docs state it. This is the chosen tradeoff, not a hidden leak. |
| The temp dir is cleaned by the finalizer on the post-worker early return, not an explicit `finally` | The worker has completed before the return; CPython refcounting finalizes immediately and the new test asserts the directory is gone. No leak. |
| The group-unknown test uses a JSON decode error rather than a timeout | `_tg_call` maps it to `_TG_UNKNOWN` through the same proxy-garbage path; the test exercises the real tri-state and the group send. |
| The docs still say music tagging is "bounded" | The next sentence explicitly states the worker is never cancelled and the temp dir outlives it; the start, not the thread duration, is budget-gated. Accurate. |

## 6. Final verdict

**PASS.** No blocking findings and no Low findings remain. NF2-R and NF2-D are fixed; all 17
original findings and R1–R9 are fixed; the whole change set is green (targeted 473 passed, full
3494 passed / 2 skipped, pyflakes rc=0) with no scope creep, unauthorized file or weakened
tri-state test. Owner-only live checks remain: real upload throughput against the payload-derived
timeout, Telegram flood behavior, photo-post DSP responses, and wmplay delivery.
