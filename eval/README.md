# Evaluation tooling

Offline checks, live probes and the agent-harness experiment live here. Offline checks run
anywhere, and the headless harness has pytest coverage in `tests/test_headless_harness.py`.
Most live probes need provider keys from the environment or a local `.env` (values are never
printed) and spend real quota, so they are run by hand;
`search_parity_probe.py` is keyless (public sources only), and `live_smoke_probe.py` needs
`TEST_BOT_TOKEN` and a non-production `TEST_BOT_TARGET`.

## Offline checks

| Script | Checks |
|---|---|
| [keys_audit.py](keys_audit.py) | Every translation key the code requests exists in the table. |
| [search_coverage_check.py](search_coverage_check.py) | Search triggers, comparison parsing, official-site detection. |
| [search_offline_check.py](search_offline_check.py) | The search pipeline over [search_cases.json](search_cases.json). |
| [search_trigger_corpus.py](search_trigger_corpus.py) | 35 should-search and 20 should-not phrasings against the freshness regex (offline ruler). |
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
| [provider_caps_probe.py](provider_caps_probe.py) | Munito capabilities per request parameter. |
| [image_probe.py](image_probe.py) | Cloudflare and Pollinations responses for real bot requests. |
| [live_smoke_probe.py](live_smoke_probe.py) | End-to-end run through the test bot: streaming smoothness and search. |

## Persona measurement

[persona_models.py](persona_models.py) runs the questions from
[docs/PROMPT_EVAL.md](../docs/PROMPT_EVAL.md) across models and scores them on the same rubric.
Question corpora: [persona_questions.json](persona_questions.json),
[persona_questions_casual.json](persona_questions_casual.json) and
[persona_questions_multilingual.json](persona_questions_multilingual.json).

## Headless scenarios

[headless/runner.py](headless/runner.py) runs the real bot code in a subprocess against loopback fakes:
a fake Telegram Bot API, a fake Munito SSE endpoint, a fake Gemini REST endpoint used through the
real Google GenAI SDK, plus fake Groq, Cloudflare, Pollinations and search endpoints. The headless
HTTP session resolves loopback only, so a missing fixture cannot reach the live network. No tokens,
Docker or VM are involved; the bot server binds `127.0.0.1` and refuses to start when `SPACE_ID` or
`SPACE_HOST` is set.

```bash
python eval/headless/runner.py --list
python eval/headless/runner.py --scenario plain_stream
python eval/headless/runner.py --all
```

A scenario JSON describes scripted provider responses, incoming updates (text, photo, voice,
caption), optional safe `env` overrides (only non-transport tuning switches such as
`WEB_SEARCH_ENABLED`), Telegram fault injection (`telegram_faults`), per-message edit rate limiting
(`telegram_limits`), search fixtures (`search`, including `ddg_lite_html` and `ddg_full_html`) and
assertions. Each run writes `transcript.json`, a readable `transcript.md` preview, `trace.json`,
`state.json` and the bot logs under the output directory (default: `%TEMP%/lumen-headless/<pid>`,
per process so concurrent runs do not overwrite each other; override with `--out`); failed runs
write the same artifacts with `ok: false` plus `error.txt`.
Set `HEADLESS_KEEP_RUN_DIR=1` to keep the temporary state directory. Bundled scenarios cover a plain
stream, Munito-to-Gemini failover, automatic continuation after a broken stream, `/stop` mid-stream,
duplicate update deduplication, photo vision, voice transcription, search snippets, `/draw` through
Cloudflare and a Telegram 429 retry.

## Agent-harness experiment

[HARNESS_EVAL.md](HARNESS_EVAL.md) documents the experiment on whether automatic `AGENTS.md`
edits help an agent solve tasks: method, commands and the limitations of the sandbox.
[harness_weak_agents.md](harness_weak_agents.md) is the deliberately weak `AGENTS.md` variant
used as a comparison input through `--agents-md`; [tasks.json](tasks.json) is the task set, and
[RESULTS.md](RESULTS.md) is the dated run log.

## Reference material

[reference_questions.md](reference_questions.md) is the question set for manual comparison runs
against Claude; it pairs with [docs/CLAUDE_PARITY.md](../docs/CLAUDE_PARITY.md).
