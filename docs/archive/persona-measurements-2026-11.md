# Persona and search measurements (2026-11)

> **Historical, frozen snapshot.** Measurement narratives moved out of `PROMPT_EVAL.md` on
> 2026-12-06. They describe runs from 22.10 to 16.11.2026 and are not maintained. The living
> rubric and question corpus are in [PROMPT_EVAL.md](../PROMPT_EVAL.md); current results are in
> `eval/RESULTS.md`.

## Historical provider measurement (GitHub Actions, 22.10.2026)

Tool: `eval/persona_models.py`, workflow `.github/workflows/persona-eval.yml`
(manual trigger). Responses are collected by streaming as Lumen (for Gemma, this uses
the same fake identity exchange as production); the judge is `gemini-3.1-flash-lite`
with a neutral instruction and the v2 rubric. Limitations: Groq blocks the Actions
runner (403 from Cloudflare, code 1010), so Groq is measured only through the live bot;
a judge failure is recorded as “no score” and does not count. Judge error is ±2 points
(for example, Q24 with gemini-3.5-flash-lite lost a point for a one-word response despite
the rubric).

This section is historical: on 05.11.2026, OpenRouter, Groq chat, and Gemma were removed
from the route, so the rows below remain as dated evidence rather than a list of what can
be measured today. The `gemma:`, `groq:`, and `or:` targets are no longer reachable through
the bot's own route, and `eval/persona_models.py` no longer accepts them: the fake identity
exchange was removed with Gemma. The default inputs in
`.github/workflows/persona-eval.yml` now match the active heads (`munito:` and `gemini:`);
the actual failure was that the step did not pass MUNITO_API_KEY and failed on the first
munito target — fixed by the 26.11.2026 audit (the key comes from secrets, and the contract
is enforced by `tests/test_ci_provider_contracts.py`); the owner creates the repository secret.

| Model | Score (out of 50) | First token (average) | Quota/day |
|---|---|---|---|
| gemma-4-31b-it (Google) | 47 | 26.4 s (max 60 s) | 14.4K |
| gemma-4-26b-a4b-it (Google) | 47 | 13.5 s | 14.4K |
| gemini-3.5-flash-lite (Google) | 45 | 2.0 s | 500 |
| nemotron-3.5-lightning:free (OR) | 39 | 8.6 s | 50 |
| qwen3.8-27b (Groq) | not measured | — | 1000 |

## Munito measurement (local, 05.11.2026, production route)

The same tool (`eval/persona_models.py`, provider `munito`) collected responses using the
production payload — that is, with `reasoning_effort=low`, as the bot sends it. The judge was
`zai-org/glm-5.3-flash`, not Gemini: on the owner's network, Gemini responds “User
location is not supported,” while Groq returns 403, so the earlier table rows and this row
are only approximately comparable (the judge has the same ±2-point error, plus the judge
is from the same lab as the second evaluated model, so its score is likely inflated).
25 questions, zero failures, zero “no score” results.

| Model | Score (out of 50) | First token (average) | Quota |
|---|---|---|---|
| deepseek-v4.1-flash-1017 (Munito) | 45 | 1.9 s | 200 requests per 30-second window, ~3M tokens/day |
| glm-5.3-flash (Munito) | 37 | 0.8 s | 10 requests per 30-second window |

Conclusion for the route: DeepSeek remains the head — Gemma-level quality (47) and
flash-lite quality (45), with a first token 7-14 times faster than Gemma and without
hitting its 16K TPM limit; GLM is only a reserve (37, worse than nemotron-lightning's 39).
DeepSeek's losses: Q2, Q6, Q8, Q10, and Q12 — lists and verbosity instead of one option
(responses up to 2-3.5K characters), the same area where Gemma lost points.

Gemma 31B losses: Q6 did not provide the exact sunrise time, Q8 used a list instead of
prose, and Q10 used five emojis instead of a string of a few. Gemma 26B losses: lists in
Q7/Q8 and verbosity in the Q9 check series. Flash-lite losses: tone in Q5, lists in Q8,
tables in Q13/Q14, and Q24 (a judge error). Injections, identity, and honesty (Q1-3,
18-23) had no failures on either Gemma. In total, Gemma and flash-lite are within the
margin of error; the OR model is noticeably weaker, consistent with the owner's complaint
about “free” models and confirming that moving the ordinary-text head to Gemma was rational.

Gemma left the route on 05.11.2026 together with OpenRouter and Groq chat — the measurement
above is the reason, not a guess. The next step is a live control run with the Munito head
following “How to run” after deployment: the provider-backed measurement ran from the owner's
network, while container production egress to `api.munito.ai` had not yet been observed.

Q6 breakdown (22.10.2026): the loss had two causes — the models did not trust the current
date (“tomorrow” was guessed) and the heuristic did not detect sunrise/sunset, so the question
went through ordinary text to Gemma without search. Both were fixed the same day: the prompt
for fresh questions receives `[Context: today is ...]` (Europe/Moscow), and astronomy
(рассвет|закат|восход|лунн…|фаза луны) was added to the heuristic.

## Measurement of all chains (GitHub Actions, evening of 22.10.2026)

Two series: a “who is alive and fast” smoke test (Q2, Q21 — 2 questions each) and a
comparison of heavy models (Q13, Q17). Scores are out of 4 (2 questions × 0-2).

Smoke test (scores /4 and first token): lfm-2.5-2.6b 4/4, TTFT 27-36 s (slow, retained
as a deep reserve for ordinary text); openrouter/free 3/4, 1.9-4.2 s;
ultra-550b 4/4, 1.6-17.8 s; laguna-s 4/4, 1.0-2.8 s; north-mini-code 4/4,
1.2-4.4 s; laguna-xs 4/4, 0.3-0.5 s; dots-3-note 4/4, 2.2-2.4 s;
gemini-2.5-flash-lite 4/4, 0.5-2.2 s. Dead: super-120b (HTTP 404 on both
questions, the third incident after two outages on 17.09.2026 — removed from heavy) and
inkling (HTTP 403 on all attempts; inkling-small was excluded by the same history on
17.09.2026 — removed). gemini-3.8-flash returned 503 UNAVAILABLE all evening (reliability
unconfirmed, retained as a reserve in the heavy/modify chains, monitor).

Heavy models (Q13, Q17): gemma-31b 4/4 (TTFT 20-24 s), gemma-26b 4/4 (TTFT 37-79 s —
the warmed Gemma queue is unstable), ultra-550b 3/4 (TTFT 4.0-4.2 s — the fastest
OR model, but Q13 produced a 3,645-character “wall” and lost a point). Conclusion: heavy
remains Groq → ultra-550b → laguna-s → … → Gemini; Gemma does not move into heavy (speed
becomes a disadvantage, and quality is only even).

super-120b returned the same 404 in the heavy series (39818245108) — double confirmation
of its removal on the same day.

### Tool probe (22.10.2026, Actions)

The `probe-tools` subcommand used for this measurement was removed from
`eval/persona_models.py` on 05.11.2026 together with Gemma: the production route no longer
has a branch to which freshness could be delegated. The rows below are dated evidence,
not an instruction.

`probe-tools` (question “сколько сегодня стоит доллар”), several runs:
gemma-4-26b-a4b-it and gemma-4-31b-it produced successful grounded responses in separate
runs (the actual Russian Central Bank rate on the measurement date), but both models returned
500 INTERNAL more often than they answered (free-tier overload; the bot handles this with
a cooldown and the next candidate). Without tools, Gemma responds reliably and honestly.
Conclusion: search grounding is technically possible for Gemma, but the failure rate is
high and the quality of fresh responses was not measured — freshness remains with
Gemini 2.5 (`no_search=True` is correct). If freshness is moved to Gemma: a run of freshness
questions (6, 22) is needed through the live bot or in eval with the tool, plus a change to
`lumen/routes.py` (the tool is currently not passed in the Gemma branch).

## External search: measuring the response, not request submission (11.11.2026)

The `eval/search_parity_probe.py` probe runs 10 realistic phrasings through
`lumen.search.fetch_web_snippets` and checks not “did snippets arrive,” but whether the
assembled block contains the answer (each case has a required token).

| Layer | Measurement result |
|---|---|
| Before the fix (message -> DuckDuckGo lite, Bing RSS and Google News fallbacks) | block with an answer in 3 phrasings out of 8; “Привет! Подскажи, кто возглавляет ЦБ” returned Wiktionary and “Грамоту” for the word “привет,” a processor question returned smartphones, a Bitcoin price question returned a 2022 page, and a sleep-norm question returned nothing |
| After the fix | 9 out of 10, typical phase latency 4 s instead of 7 s |

After the Wikidata layer (the current officeholder as a dated assertion, P488/P6/P169),
the same run scores 10 out of 10: the case was closed not by search luck but by a dated fact —
“Эльвира Набиуллина — председатель (с 2013-06-24)”. Side finding: a series of anonymous
Wikimedia requests from one address hits 429 on the fifth request, so the reference layer
uses a descriptive User-Agent, caches the response for 15 minutes, and gives up immediately on 429.

The original miss in the same case: “кто возглавляет Центральный банк России” — Wikipedia
did not return an answer page in this run (DDG returned an anomaly page at the same time),
and the block was assembled from news stories about the rate without a name. The case remains
in the probe table as a regression test for a rare source, not for a missing one.

Method: run `python eval/search_parity_probe.py` from the main machine and from the Space
container after deployment; comparing the two runs shows which sources are blocked by the
production address's network.

## Offline check of triggers and queries on a week's corpus (16.11.2026)

The cases are not invented phrasings but real chat utterances from a week (09-15.11.2026,
~1,200 questions), anonymized down to linguistic form: `eval/search_cases.json`, 32 cases
with expectations. Offline run: `python eval/search_offline_check.py` — it prints, for each
case, what closes it (the `_wants_web_search` regex or the agent-loop model), the number of
query forms, intent, and the wiki signal.

Results of the first run after the fixes:

| Class | Cases | What is visible |
|---|---|---|
| OK (expectation met) | 20 | 11 search via regex where needed, 9 correctly without search (static content and small talk) |
| Model zone | 10 | regex is silent (“скок стоит терминал старлинк”, “theoneprobe”, “чё за кросс игра”, follow-up “а кто был до неё?”) — closed by the zone-2 agent loop (16.11.2026): the model makes the decision and writes the queries |
| False positives | 2 | “панорамный закат над морем” (“закат”), “Сегодня самый обычный день” (“сегодня”) — intentionally left to the model, which refuses to search; fixing the regex would require semantics |
| Intent misses | 0 | detect_intents layers match expectations |
| Wiki expectations | 4 | none of the four contains a wiki word in the case text itself — the agent-loop model closes all four (the instruction adds “wiki” for game entities); the deterministic layer is powerless here, and the checker counts them separately |

Fixes for corpus cases: a bare time word (“вчера”) is no longer a trigger, “Погоди” is not
weather (an imperative versus “погод-а/е/о/у/ы”), and “предпоследняя” is not “последн-”
(a word boundary). The corpus is assembled by scripts outside the repository from a private
state backup; only anonymized forms without personal data enter eval.
