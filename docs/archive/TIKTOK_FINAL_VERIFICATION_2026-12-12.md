# TikTok Fix Set — Independent Final Verification (2026-12-12)

**Verdict: PASS.** No blocker was found in the locally verifiable scope. The four live,
owner-only checks remain unverified and are listed in section 4.

## Target and environment

| Item | Value |
|---|---|
| Worktree | `C:\Dev\lumen\.qoder\worktrees\tiktok-audit` |
| Branch | `agent/tiktok-audit` |
| Baseline HEAD | `8dfbf33` (`origin/main`; worktree is one commit behind shown `main`, irrelevant to this diff) |
| Change set | Uncommitted cumulative diff: 13 modified tracked files, 6 untracked archive reports |
| Runtime | Windows x64, Python `3.13.17`, `C:/Dev/lumen/.venv/Scripts/python.exe` |
| Constraints | Read-only acceptance. No product/test/config edit, no commit, no `.env`, no live network, bot not started |

The audit scope is the cumulative TikTok fix set described by
`docs/archive/TIKTOK_AUDIT_2026-12-12.md`, `docs/archive/TIKTOK_AUDIT_CROSSCHECK_2026-12-12.md`
and the four review rounds, with `docs/archive/TIKTOK_FIX_REVIEW_2026-12-12_ROUND4.md` as the
controlling final review.

## 1. Commands and exact results

All commands ran from the worktree. Results are the actual final summary lines.

| # | Command | Result |
|---|---|---|
| 1 | `python -m pyflakes bot.py lumen/tiktok.py lumen/tiktok_flow.py lumen/transport_calls.py lumen/lang.py lumen/message_core.py lumen/system_prompt.py bot.py tests/test_bot_tiktok.py tests/test_bot_transport.py tests/conftest.py` | **rc=0**, no output |
| 1b | `python -m pyflakes bot.py lumen/*.py tests/*.py eval/*.py` (AGENTS.md gate) | **rc=0**, no output |
| 2 | `python -m pytest tests/test_bot_tiktok.py tests/test_bot_transport.py tests/test_audit_fixes_30_11.py -q --basetemp=…/lumen_verify2_targeted` | **473 passed**, 0 failed, 0 skipped, 6 warnings, **22.37 s** |
| 3 | `python -m pytest tests/test_lumen_status.py tests/test_bot_state.py -k tiktok -q --basetemp=…/lumen_verify2_adj` | **6 passed**, 0 failed, **552 deselected**, 1 warning, **0.10 s** |
| 4 | `python -m pytest -q --basetemp=…/lumen_verify2_full` | **3494 passed, 2 skipped, 0 failed**, 6 warnings, **125.62 s** |
| 5 | Targeted suite re-run with a fresh basetemp | **473 passed**, 0 failed, 0 skipped, **22.54 s** — identical counts, no flake |
| 6 | Language-resolution script for `tiktok_delivery_unconfirmed` | `langs 25 table 25 bad []` |
| 7 | `git diff --check` | **rc=0** |

Step 5 determinism: both targeted runs produced exactly `473 passed` with no failures or skips.

## 2. Acceptance matrix

| # | Criterion | Verdict | Evidence |
|---|---|---|---|
| A1 | All 17 findings F1–F12 + N1–N5 fixed; no PARTIAL / NOT FIXED | **PASS** | Round-3 table: `17 FIXED · 0 PARTIAL · 0 NOT FIXED`. Round 4 confirms all 17 remain fixed and closes the only round-3 residual, NF2 (`NF2-R`, `NF2-D` FIXED). Independently spot-checked in the diff: F1 reserve-after-media-slot with effective cap and `size_hint` retry gate; F2 `TelegramRetryAfter` branch for `retries == 0` with capped wait; F3 typed `_DownloadResult` (`ok/too_big/transient/empty`) and reason mapping; F4 canonical-URL short-circuit; F5 cover resize and audio probe under the probe semaphore; F6 docs/comment `min(8, MEDIA_GLOBAL_CONCURRENCY)`; F7 one hydration fetch + shared DSP/iTunes throttle; F8 dead `TelegramEntityTooLarge` branch/import removed; F9 cap read through `lumen_tiktok`; F10 corrected comments; F11 `_normalize_tikwm_base_url` + valid-fallback selection; F12 50 MB slide cap + pre-probe skip; N1 deadline/stop gates, exact send clip, 0.05 s epsilon, bounded stages, status deletion on `/stop`; N2 dedicated unconfirmed outcome for single video, audio and both slideshow send sites; N3 `FSInputFile` from a live temp dir, buffer released, cleanup in `finally`; N4 page-state tuple with negative caching only on `_DSP_PAGE_OK`; N5 prompt phrase only. |
| A2 | Docs updated consistently | **PASS** | `docs/ENVIRONMENT.md`: payload-derived media timeout, `min(8, MEDIA_GLOBAL_CONCURRENCY)` slide concurrency, probe-semaphore music scope, TikWM URL normalization. `docs/INVARIANTS.md`: 429 extra-attempt rule, payload timeout/clip, stage gates, non-cancelled tagging worker and accepted error-channel work. `docs/PIPELINES.md`: download-reason honesty, slideshow budget/retry, music single-buffer upload, delivery outcome. `README.md:50` already says “without watermarks where possible”, so no README edit was required. |
| A3 | `tiktok_delivery_unconfirmed` resolves for all 25 supported languages | **PASS** | Script imported `lumen.lang`, compared `t(lang, key)` with the source table for every entry of `SUPPORTED_LANGS` (25 languages) and checked non-empty and key-not-leaked: `langs 25 table 25 bad []`. The key is deliberately split between `STRINGS` (6 core) and `LANG_PACKS` (19), and resolution matched all 25. |
| A4 | Diff scope only allowed files; protected files limited to system_prompt N5 line; no dependency change | **PASS** | `git diff --name-only` = 13 files: `bot.py`, `docs/ENVIRONMENT.md`, `docs/INVARIANTS.md`, `docs/PIPELINES.md`, `lumen/lang.py`, `lumen/message_core.py`, `lumen/system_prompt.py`, `lumen/tiktok.py`, `lumen/tiktok_flow.py`, `lumen/transport_calls.py`, `tests/conftest.py`, `tests/test_bot_tiktok.py`, `tests/test_bot_transport.py`. Six untracked files are only the audit/cross-check/four review reports. `git diff -- Dockerfile .github lumen/security.py lumen/router_config.py opencode.json .dockerignore` is empty. `system_prompt.py` diff is exactly one changed line (`@@ -11,7 +11,7 @@`), the N5 “without watermarks where possible” phrase. `requirements.txt` and `requirements-dev.txt` are unchanged (no dependency diff). |
| A5 | Secret hygiene | **PASS** | Counts over the tracked diff: `ghp_`=0, `github_pat_`=0, `gho_`=0, `Authorization:`=0, `.env`=0, `credentials.json`=0, `token.json`=0, `api_key`=0, `Bearer `=0. In the untracked reports, `.env` appears only in “no `.env` read” procedural sentences. The single new `token=` occurrence in tests is a synthetic negative URL used to assert that proxy normalization rejects a query string (`assert _normalize_tikwm_base_url("https://proxy.example.com?token=...") == ""`); no value is real and no secret was printed. |
| A6 | No user data, live identifiers or media bytes added | **PASS** | Added test content uses synthetic hosts/IDs (`example.com`, `@u`, numeric chat IDs). No signed URLs (`X-Amz`, `Signature=`, `expires=`), no `data:`/base64 payloads, and no long base64-like literals in added test lines. Archive docs use placeholder links such as `…/@u/video/123`. |
| A7 | New tests are behavioral; no assertion-free/self-comparison tests; transport tri-state not weakened | **PASS** | AST scan of the changed test modules found no new test function without an `assert` or `pytest.raises` (the only no-assert function, `tests/test_bot_transport.py:133`, is a pre-existing no-op outside the diff). No self-comparison assertions matched. `tests/test_bot_transport.py` diff is **+90/−0** (purely additive 429 tests), `tests/test_audit_fixes_30_11.py` is untouched, and all tri-state tests pass in the targeted run. New TikTok tests drive real handlers/flows and assert user-visible outcomes, including the end-to-end media-group unknown case. |
| A8 | Live owner-only checks | **UNVERIFIED** | Cannot run under the worktree policy (no live network/credentials/bot). Enumerated in section 4; not reported as failures. |

## 3. Diff scope and secret hygiene detail

Changed-file statistics (`git diff --stat`):

```
 bot.py                      |  104 ++-
 docs/ENVIRONMENT.md         |   10 +-
 docs/INVARIANTS.md          |    3 +
 docs/PIPELINES.md           |    7 +-
 lumen/lang.py               |   40 +
 lumen/message_core.py       |    4 +-
 lumen/system_prompt.py      |    2 +-
 lumen/tiktok.py             |  121 ++-
 lumen/tiktok_flow.py        |  411 ++++++++--
 lumen/transport_calls.py    |   29 +-
 tests/conftest.py           |    3 +
 tests/test_bot_tiktok.py    | 1830 ++++++++++++++++++++++++++++++++++++++++++-
 tests/test_bot_transport.py |   90 +++
 13 files changed, 2475 insertions(+), 179 deletions(-)
```

- No `Dockerfile`, `.github/*`, `lumen/security.py`, `lumen/router_config.py`, `opencode.json`
  or `.dockerignore` change; `git diff` for those paths is empty.
- `lumen/system_prompt.py`: one line only (N5 phrase).
- No `requirements*.txt` change; no new dependency.
- No commit was made and no product/test/config file was edited during verification. The only
  file created by this task is this report.

## 4. Unverified owner-only items

These require live network, real credentials or the running bot and were intentionally not run:

1. **Real upload throughput vs. the payload-derived timeout** (`TELEGRAM_MEDIA_TIMEOUT` base
   25 s + ~1 s/MiB, capped at 180 s) on the real uplink. What it would establish: whether the
   derived budget is sufficient for typical large videos and does not truncate legitimate uploads.
2. **Telegram flood behavior in production.** The local tests cover the 429 path with fakes; what
   remains unverified is how the live API spaces real `retry_after` responses and whether the
   single bounded extra attempt avoids escalation.
3. **Photo-post DSP responses.** Real TikTok hydration pages for photo posts and real iTunes
   Lookup responses; local tests use synthetic payloads. What it would establish: that the
   page-state classification (`ok` / `missing` / `paused` / `unavailable`) matches live markup.
4. **wmplay delivery.** The lowest video variant is exercised only with fakes; a live download
   and Telegram upload would establish that the fallback variant is accepted and delivered.

None of these is marked failed: the local acceptance scope has evidence for all required checks.

## 5. Final verdict

**PASS.** The cumulative TikTok fix set at HEAD `8dfbf33` plus the uncommitted diff passes both
pyflakes gates, the targeted suite (`473 passed`, deterministic across two runs), adjacent TikTok
coverage (`6 passed`), and the full gate (`3494 passed, 2 skipped, 0 failed`). All 17 findings are
fixed with no PARTIAL/NOT FIXED remaining, the dedicated unconfirmed text resolves in all 25
languages, the diff is within the allowed scope with only the authorized N5 prompt line among
protected files, and no secret, user data or media bytes were added.

**Blockers: none.** Acceptance is limited to the local scope above; the four live owner-only
checks in section 4 remain unverified.

## 6. Post-merge addendum (PR #89)

After this verification was written, the branch was committed and PR #89 was opened; `main` had
advanced to `00c9aa1` (PRs #86–#88), so `origin/main` was merged into `agent/tiktok-audit` (merge
commit `8c21403`). The conflict in `lumen/system_prompt.py` was resolved by taking main's
restructured prompt, which already contains the qualified "without watermarks where the source
allows" wording and the watermarked-fallback note; the N5 test was updated to that form
(`tests/test_bot_tiktok.py:3708`). The PR net diff vs `origin/main` is **19 files** (13 code/docs/test
files + 6 archive reports), and there is **no net `lumen/system_prompt.py` change**.

Post-merge verification on the merged tree:

- targeted suite: **473 passed**, 0 failed, 0 skipped
- full gate: **3508 passed, 2 skipped, 0 failed**
- pyflakes: **rc=0**
- `git diff --check`: **rc=0**; no secret patterns in the diff

The earlier 3494/13-file numbers in sections 1–5 are the pre-merge record; the post-merge numbers
above are authoritative for PR #89.
