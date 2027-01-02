# Evaluation tooling

Offline checks, live probes and the loopback headless harness live here. Offline checks run anywhere; the headless harness has pytest coverage in `tests/test_headless_harness.py`. Most live probes need provider keys from the environment or a local `.env` (values are never printed) and spend real quota, so they are run by hand. `search_parity_probe.py` is keyless (public sources only), and `live_smoke_probe.py` needs `TEST_BOT_TOKEN` and a non-production `TEST_BOT_TARGET`.

## Offline checks

| Script | Checks |
|---|---|
| [keys_audit.py](keys_audit.py) | Every translation key the code requests exists in the locale table. |
| [search_coverage_check.py](search_coverage_check.py) | Search triggers, comparison parsing, official-site detection. |
| [search_offline_check.py](search_offline_check.py) | The search pipeline over [search_cases.json](search_cases.json). |
| [search_trigger_corpus.py](search_trigger_corpus.py) | 35 should-search and 20 should-not phrasings against the freshness regex. |
| [effort_grid.py](effort_grid.py) | Automatic reasoning-effort selection against manual labels. |
| [smoke_review.py](smoke_review.py) | Saved live smoke answers: correctness signals, style, search evidence. |

## Live probes

| Script | Measures |
|---|---|
| [agent_loop_probe.py](agent_loop_probe.py) | The model-written search loop: queries, steps, failed sources, tokens. |
| [search_parity_probe.py](search_parity_probe.py) | Whether the external search layer finds an answer that needs fresh data. |
| [zone2_probe.py](zone2_probe.py) | Model-chosen search where the trigger regex stays silent. |
| [no_search_honesty_probe.py](no_search_honesty_probe.py) | Whether an unsearched answer invents sources. |
| [munito_probe.py](munito_probe.py) | Munito model availability, limits, time to first token. |
| [provider_caps_probe.py](provider_caps_probe.py) | Provider capabilities per request parameter. |
| [image_probe.py](image_probe.py) | Cloudflare and Pollinations responses for real bot requests. |
| [live_smoke_probe.py](live_smoke_probe.py) | End-to-end run through the test bot: streaming smoothness and search. |
| [smoke_bot_suite.py](smoke_bot_suite.py) | Live smoke suite through `@lumen_smoke_bot` in the private test group; saves answers for [smoke_review.py](smoke_review.py). Questions in [smoke_questions.json](smoke_questions.json). |

## Persona measurement

[persona_models.py](persona_models.py) runs the questions from
[docs/PROMPT_EVAL.md](../docs/PROMPT_EVAL.md) across models and scores them on the same rubric.
Question corpora: [persona_questions.json](persona_questions.json),
[persona_questions_casual.json](persona_questions_casual.json),
[persona_questions_heldout.json](persona_questions_heldout.json) and
[persona_questions_multilingual.json](persona_questions_multilingual.json).
The realistic sets are [realistic_questions.json](realistic_questions.json)
(32 questions) and [realistic_questions_heldout.json](realistic_questions_heldout.json)
(12 held-out).

## Headless scenarios

[headless/runner.py](headless/runner.py) runs the real bot code in a subprocess against loopback fakes:
a fake Telegram Bot API, a fake Munito SSE endpoint, a fake Gemini REST endpoint used through the
real Google GenAI SDK, plus fake Groq, Cloudflare, Pollinations, search and `/read` relay endpoints. The headless
HTTP session resolves loopback only, so a missing fixture cannot reach the live network. No tokens,
Docker or VM are involved; the bot server binds `127.0.0.1` and refuses to start when `SPACE_ID` or
`SPACE_HOST` is set.

The full offline path is one command:

```bash
python eval/headless/runner.py --all
```

Other entry points:

```bash
python eval/headless/runner.py --list
python eval/headless/runner.py --scenario plain_stream
```

A scenario JSON describes scripted provider responses, incoming updates (text, photo, voice, caption,
media group), optional safe `env` overrides (only non-transport tuning switches such as
`WEB_SEARCH_ENABLED` or `MUNITO_ENABLED`), Telegram fault injection (`telegram_faults`), per-message edit rate limiting
(`telegram_limits`), search fixtures (`search`, including `ddg_lite_html` and `ddg_full_html`), page relay fixtures
(`read_page.pages`), and assertions. Steps support `message`, `callback` (including `data_from: reply_markup`),
`restart` (graceful stop and restart on the same state directory), `sleep`, `wait_for` and `wait_idle`.
Each run writes `transcript.json`, a readable `transcript.md` preview, `trace.json`,
`state.json` and the bot logs under the output directory (default: `%TEMP%/lumen-headless/<pid>`,
per process so concurrent runs do not overwrite each other; override with `--out`); failed runs
write the same artifacts with `ok: false` plus `error.txt`. A failed step reports its step number and action;
the final summary lists every failed scenario with its `error.txt` path.
Set `HEADLESS_KEEP_RUN_DIR=1` to keep the temporary state directory.

Bundled scenarios cover plain streaming through Munito and Gemini, long-message splitting, Munito-to-Gemini
failover, provider hangs and model timeouts, total provider failure, automatic continuation after a broken
stream, `/stop`, the DM stop square and group stop callbacks (including another user's ignored stop),
duplicate update deduplication, photo vision, two-photo albums, voice transcription and Gemini audio fallback,
search snippets, site/YouTube links with the Gemini daily-limit refusal, guest inline answers, `/draw` through
Cloudflare, draw refusal without an image call or charge, TTS failure with quota refund, restart with persisted
state, the agent loop with `web_search` and `read_page` tools, page reading with an invented URL and a relay 401
pause, and Telegram 429 retries. Each scenario must have assertions; an assertion-free scenario fails.

The fakes follow the official wire shapes where the bot observes them (Telegram Bot API messages, callbacks,
guest queries and flood parameters; OpenAI-compatible stream chunks, `include_usage`, tool calls and `[DONE]`;
Gemini `alt=sse` streaming, error statuses and usage metadata; Groq transcription JSON; Cloudflare Workers AI
image JSON; the relay `/read` contract with the proxy secret). They are still stubs: a passing run proves the
local path and error handling, not real Telegram rendering, provider quality, quotas or network egress.

## Reference material

[reference_questions.md](reference_questions.md) is the question set for manual comparison runs
against Claude; it pairs with [docs/CLAUDE_PARITY.md](../docs/CLAUDE_PARITY.md).
