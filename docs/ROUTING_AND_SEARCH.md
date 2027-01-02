# Routing and search

Every message is routed afresh. This document describes how the router chooses providers and models, how reasoning effort is picked, how external search and the model-driven search loop work, and how page reading fits in. The module map is in [ARCHITECTURE.md](ARCHITECTURE.md#module-map).

## Providers

There are two chat providers and one transcription service:

- **Munito AI** (`munito`) serves other vendors' open models over an OpenAI-compatible endpoint. It is the head of every plain-text and image route: `deepseek-ai/deepseek-v4.1-flash-1017` → `deepseek-ai/deepseek-v4.1-flash-1214`. The provider is an off-switch: `MUNITO_ENABLED=0`/`false`/`off` or an empty `MUNITO_API_KEY` removes it and the routes fall back to Gemini.
- **Google Gemini** (`gemini`) is the reserve for text and images and the only provider for links, video, audio, native PDF input, grounded search and TTS. Its heavy and search chains live in `lumen/router_config.py`; on freshness routes the model that currently carries the search-grounding quota (`gemini-2.5-flash-lite`) is ordered before the 3.x line, and `gemini-4-hydrogen` waits at the tail until its free-tier quota is confirmed on the dashboard.
- **Groq Whisper** is not a chat provider. It transcribes voice notes and audio attachments (`whisper-large-v3-turbo`) before the text enters the normal text route. Without a key, or above `VOICE_TRANSCRIBE_MAX_BYTES` (10 MB), the audio goes to Gemini instead.

The reason for one primary plus one reserve: Munito's free tier answers `503 no free capacity` when it has no spare capacity, so a route without a reserve would be silence for every user at once. Gemini stays the only provider for the capabilities Munito does not have.

Every provider except the last one leaves `ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC` (15 s) of the route budget for the next one: a provider that accepts the request and never answers must not be able to eat the whole budget, or the failover to the reserve never happens and the person waits the full budget for an error message.

## Route matrix

| Input | Route |
|---|---|
| Plain text, no freshness need | Munito chain; Gemini heavy chain as the reserve |
| Plain text, freshness need | Munito head plus the external evidence block; Gemini search chain as the reserve |
| Image attachment, no freshness | Munito vision chain; Gemini heavy chain as the reserve |
| Image attachment with freshness | Gemini search chain only (one multimodal call) |
| Video or audio attachment | Gemini heavy or search chain; a voice note is transcribed first and then follows the text route |
| Website or YouTube link | Gemini link chain (search variant when freshness is needed) — nothing to escalate to |
| Document or PDF | Gemini heavy or search chain (Gemini reads PDFs natively) |
| Sticker | Falls under the image row: Munito vision first, Gemini heavy as the reserve. A video sticker goes to the video row; an animated Lottie (`.tgs`) sticker carries no analyzable media and is skipped instead of failing the turn |
| Album (`media_group_id`) | Buffered and answered once under the chat lock; each photo follows the image row |
| Edited message | No handler: an edit never starts a new answer |
| Group message without a mention | Passive background, recorded for context; a TikTok link still downloads only when `TIKTOK_GROUP_REQUIRE_MENTION=0` (default `1` keeps it passive) |
| Guest chat | Inline mode: one HTML article through `answerGuestQuery`, never a stream |
| Reply to an earlier photo | The replied photo is the current attachment, excluded from the "past photos" block |
| `/tts` | Gemini TTS models only |
| Draw request | Cloudflare Workers AI first, Pollinations as the reserve |
| TikTok link | TikWM download path, no chat model involved |

Within a provider block the order is re-sorted by measured latency before the first call (`lumen/model_speed.py`); provider blocks keep their place. Each model is tried at most once: a timeout, `429` or `5xx` moves to the next candidate. The worst case is therefore bounded by the route length times `ROUTE_MODEL_TIMEOUT_SEC`, and the whole route by `ROUTE_TOTAL_BUDGET_SEC` (a live stream may extend toward `STREAM_ROUTE_MAX_SEC`, clamped by `MESSAGE_TOTAL_BUDGET_SEC`).

## Freshness classification

The freshness classifier (`lumen/router_config.py`) decides whether a message needs current information. It combines keyword sets with structural signals, because a word list alone cannot cover the languages people use:

- Keyword base: "now", "today", "price", "who is currently…", a rolling year window, and freshness words in all 25 bot languages, plus an explicit web-search request.
- Release morphology: verb stems for release, launch, announcement, update and premiere in any gender or number, together with a question marker or a version number.
- Named-version entities: a proper noun next to a version token (5.2, GPT-6, iPhone 19 Pro, a Roman numeral, a generation word) or next to an artifact or event class word (model, season, game, election, resignation). The `Name Name x` title pattern requires a capital letter on both name words and excludes question words, so neither an ordinary lowercase phrase like "nickname for a" nor a title-case question like "What Is X?" looks like a title.
- English release phrasings such as "is out", "came out", "release date", "any news about", "did it drop", "latest version", "what's new".
- Date-dependent astronomy (sunrise, sunset, moon) triggers it as well.
- An explicit product comparison ("compare A and B", "which is better: A or B") triggers it when the question names a product or carries a version number; a syntax comparison of two languages stays a knowledge question. Video review requests and programming-error questions (`RuntimeError`, `traceback`) are explicit search intents too.
- Game and Minecraft questions: a Minecraft topic, mod/loader/shaders word, or a known game title together with a question or request ("какой мод на майнкрафт", "как установить шейдеры", "как сделать незеритовый меч", "когда выйдет GTA") triggers search, because mods, versions and recipes are too specific and change too often for model memory. A casual mention without a question stays a normal knowledge reply.
- Broader domain questions: a question or request naming tech products, phones, computers or AI models; shopping/price/comparison words; films, series, music, books or releases; travel tickets, routes, addresses or visas; fines, taxes, laws, tariffs or subscriptions; sports matches/standings; health symptoms/medicines; or space/eclipses triggers search. Pure reasoning, translation, creative writing, stable definitions ("what is X") and basic recipes stay on the normal route; a recipe still reaches TheMealDB when the model decides to search. Personal advice and taste requests are not domain queries by themselves: "посоветуй фильм" asks one clarifying question, career vocabulary (salary, promotion, résumé) stays out of the topic list, and law terms match noun forms rather than the adverb "законно". Product and service recommendations still trigger search ("recommend a laptop", "посоветуй ноутбук").

Questions about the bot's own model or version, and direct identity probes such as "ты ведь Gemini?" or "are you ChatGPT?", are suppressed when the probe is the question itself: the answer is not from the web, and search would push the model toward naming a provider (or inject unrelated model articles). An identity clause mixed with a real fresh request is removed from the classifier text rather than suppressing the whole message. Every possessive form counts, including the instrumental. Freshness prompts additionally carry today's date (Europe/Moscow) so relative days are not guessed.

## Reasoning effort

`pick_reasoning_effort` grades every message `low`, `medium`, `high` or `xhigh`, following Claude's `effort` semantics. The level drives three things at once:

- `reasoning_effort` in every Munito call. The field is computed per model tried, not per route, because `_MUNITO_CAPS` records which heads accept it; providers do not validate the value, so an off-scale level is only logged.
- `thinking_config` in the Gemini reserve (`thinking_level` for 3.x, `thinking_budget` for 2.5).
- The per-message cap on web searches: `medium` 3, `high` 4, `xhigh` 4. `AGENT_MAX_SEARCHES` overrides the table, and `0` disables the loop.

`MUNITO_REASONING_EFFORT` pins a level over auto-selection; an empty string drops the field. `EFFORT_AUTO=0` returns the previous flat scheme (the pinned Munito level, the non-heavy Gemini heuristic, no agent loop). `xhigh` is not a default because a measured logic puzzle spent the whole output budget on reasoning.

## Failure handling

Temporary failures never remove a model from a chain:

- `429` and `503`/unavailable put the model in a short cooldown (`QUOTA_RATE_LIMIT_COOLDOWN_SEC`). A failed search-planning call applies the same cooldown to the planner model instead of retrying it on every message.
- `MODEL_QUARANTINE_BAD_LIMIT` consecutive empty or garbled answers put it in an in-memory quarantine for `QUARANTINE_WINDOW_SEC` (default 900 s).
- An exclusion is a dated comment next to the chain with real evidence (production log errors or provider docs), never speculation.
- If every model in the route fails, the user's question is still written to chat history without an assistant reply, so the next follow-up keeps the topic instead of losing it with the failed turn.

## External search

Every freshness answer gets an external evidence block attached to the prompt, regardless of which provider answers. The block is built in layers inside one deadline:

1. **Query planning.** The user's wording is cleaned into search forms; greetings, politeness, profanity, meta-asides and bare commands are dropped, chat slang such as "щас" is normalized to "сейчас", and a keyword form is derived. A follow-up without its own topic (for example, asking who held the position before, or replying "ищи" to a concrete question) borrows the previous question's topic instead of searching for a pronoun or command; a generic "что происходит сегодня" also continues the previous topic rather than becoming a world-news query.
2. **Fact APIs**, chosen per intent: Wikipedia for who/what questions (the page must carry the question's content words in its title, or densely in the first lines for person and office pages); Wikidata for the current office holder as a dated statement (chairperson P488, head of government P6, CEO P169), treating an appointment with an end date as not current; CoinGecko for crypto; exchangerate-api for FX; open-meteo for weather and for date-dependent astronomy (sunrise/sunset, and moonrise/moonset/phase for moon questions; illumination is derived from the phase because the endpoint rejects it).
3. **News feeds** for news, volatile and buying-advice questions: Google News with `when:1d`/`when:7d` plus Bing News RSS, both carrying dates and the publisher name.
4. **General web**: DuckDuckGo lite, then its full HTML endpoint, then Bing web RSS. Every layer is keyless: free API keys are reserved for agent environments, so no keyed search provider is called even if an old secret is still present in the environment.
5. **Domain sources**, added only when the query asks for that class: a free `site:youtube.com` web query for video intent; TVMaze for TV and series metadata; iTunes Search for films, music and apps; Open Library for books; GitHub issue search for errors and libraries; Hacker News (Algolia) for tech discussions; Steam Store Search for games and prices; Modrinth search for Minecraft mods, modpacks, shaders and resource packs with loader and version metadata; Minecraft Wiki search for recipes and mechanics; TheMealDB for cooking recipes; OpenStreetMap Nominatim for addresses and places; and Stack Exchange search for programming errors. All are keyless and each source has its own deadline and degrades to nothing.
6. **Official manufacturer pages.** A known brand alias (including Cyrillic transliterations of HATOR or FIFINE) adds one site-scoped query. The brand and known product words are normalized to Latin, and a free `site:` search targets the manufacturer domain. This is what prevents a shop or a review from being the only result for a product that has an official spec page. A product line keeps its own word: the query names `iPhone 15 Pro` on `apple.com`, not the brand `Apple`, because the brand is already the domain.

A comparison with an explicit frame ("compare A and B", "which is better: A or B", `vs`, `compare`) is split into one query per object, at most three; the English conjunctions (`and`, `or`) split it too, because `compare` is an English frame. A bare conjunction is never split, because "Sony and Microsoft" and "research and development" are one topic. If the model writes only one query, the evidence phase adds the missing objects itself, up to two.

Results are deduplicated by URL and title, capped at two items per publisher, ranked live numbers → encyclopaedia → news → video/code/game → web, and articles older than 90 days are dropped for "now/latest" questions (official and reference pages are kept). Each line carries the publisher, date and exact article URL (up to 512 characters; a snippet is trimmed rather than dropping its URL); Google News redirect URLs never reach the prompt. The evidence header asks the model to link the source name to that exact URL at the end of the sentence or clause (not mid-phrase) and keep a short Sources section with human labels at the end. Wikipedia and Wikidata answers are cached in-process for 15 minutes and fetched with a descriptive User-Agent; on `429` the layer gives up at once instead of consuming the message budget. If nothing comes back, the reply is honestly marked as answered without live search. Weather snippets that name a different city are dropped.

## Model-driven search loop

A freshness-flagged message does not search the user's wording once. It first runs an agentic phase, the way Claude uses its server-side `web_search` tool: the model receives a client-side `web_search` function (`tool_choice: "auto"`), writes its own standalone queries, sees the results and may refine them.

- One query is one search. `pick_reasoning_effort` bounds the count (`medium` 3, `high` 4, `xhigh` 4, `_MAX_STEPS` 3 planning calls as a loop guard). Extra `tool_calls` in an over-budget step are dropped rather than executed. A search that returns no rows spends one of two retry tokens, not a real slot, so a dead source does not force the answer back to memory.
- The evidence block is wider for the loop: ten rows and 7,000 characters instead of the six-row, 3,600-character default used for a single fact. When snippets are thin (five rows or fewer) and the relay is available, the phase reads up to two top pages with the same provenance rule and the same per-person read quota.
- The phase carries its own deadline (`evidence_phase_budget_sec`: 45 s) because it runs before the route budget exists. A planning call gets the phase remainder minus one external search, capped at 16 s (`_STEP_CALL_MAX_SEC`), and is skipped if what remains cannot feed both the call and a search.
- The answering call is deliberately not given the planning transcript: measured behavior showed both heads ignoring a transcript without a `tools` field and answering from memory. Evidence reaches the route as the usual snippet block plus `evidence_trace` listing the queries actually executed, so the model cannot cite a search it never ran. The loop produces evidence; it is not a second answer path.
- Degradation is the invariant. An unsupported model, a failed planning call, an empty result, `AGENT_TURN_ENABLED=0`, `AGENT_MAX_SEARCHES=0`, `EFFORT_AUTO=0`, `WEB_SEARCH_ENABLED=0` or a route without any tool-capable head falls back to one `fetch_web_snippets(clean_prompt)` or to no search, with the honest "answered without live search" note only when both are empty. A request for search is not a model failure: it is never counted toward cooldowns, quarantine or `model_failures`.
- Outbound searches share one process-wide daily ceiling (`WEB_SEARCH_DAILY_LIMIT`, shown in `/stats`), because one counted fetch fans out to many HTTP requests across several hosts and vertical APIs; the ceiling is a storm guard, not a polite quota.
- A planner that answers with the bare `[[SEARCH]]` marker instead of a tool call (both planners) triggers one direct fetch by the clean prompt with the previous user text as context — counted as one step/search, never re-planned, and the in-loop fallback fetch is then suppressed (`marker_fetch_done` in the turn stats). The separate post-hoc freshness retry is not suppressed: it may fetch once more by the person's wording. The marker is stripped from the preamble, the transcript and query arguments. Substantive text mentioning the marker is not a request.
- Trace provenance: answer records carry `search_mode` (`off` = search disabled, `none` = not needed this turn, `planner_munito`/`planner_gemini` = the model loop ran, `fetch` = a plain fallback fetch ran), `static_fingerprint` and `prompt_version` in flags; failure records carry the same three fields. The fingerprint hashes only the static prompt core plus the precedence sentence — the time header and memory sit outside it by design.

**Zone 2.** A regex-silent message that is substantive (`search_planner_skipped` skips greetings, thanks, acks, laughter, emoji-only and bare commands; short questions with a question mark or question word are kept, while short non-question statements stay out) also runs one agent phase with a floor of one search slot at any auto effort, because the decision itself needs the planning call. Messages with links, YouTube or media still get external evidence when the freshness classifier fires. With `EFFORT_AUTO=0` or `AGENT_MAX_SEARCHES=0` the loop stays fully off. Zone-2 prompts carry today's date like freshness prompts. The model declining to search is a normal outcome: there is no fallback fetch and no "answered without live search" note, because on a non-freshness message that note would be a lie.

**Gemini reserve loop.** The same loop exists behind `GEMINI_AGENT_TURN_ENABLED` (on by default, `lumen/agent_gemini.py`): when the route has no Munito head, or the Munito planner call failed (429/503) without evidence, Gemini receives the same `web_search` declaration, the bot executes the calls and appends `function_response` turns. A normal "no search needed" decision is not a failure and does not trigger the reserve loop. Set the variable to `0` to return to the plain fetch fallback; the SDK shapes are pinned by tests and the live reserve head remains an owner smoke check.

**Citation provenance filter.** When external evidence was injected for this turn, the answer's clickable links are checked before display and before writing to history: only article URLs present in this turn's snippets or read pages (or links from the user's message) stay clickable. Unknown domains, links reused from earlier chat history and site-root links such as `https://www.interfax.ru/` are reduced to plain labels or removed. Grounded Gemini search models keep their own grounding links; links inside code spans are untouched.

## `[[SEARCH]]` marker

A keyword heuristic only recognizes wordings it has seen, so the model can also decide. The system prompt tells it to answer with exactly `[[SEARCH]]` and nothing else when the answer hinges on a fact that could post-date its knowledge and it is not sure. The marker is intercepted before any character reaches the screen.

- On the streaming path, frames are withheld while the accumulated text could still grow into the marker; the match is case- and wrapper-insensitive, tolerates a short filler before it and repeated markers, and the marker is stripped from any answer that also carries real content. On the plain path, the provider call raises before the answer is written to history, so the control string never prompt-feeds later turns.
- `_run_route` re-raises the request instead of falling to the next model. `_handle_message_core` then runs one post-hoc evidence pass — the same agent loop — and retries the answer once with the evidence attached. If search comes back empty, that pass appends an explicit "no search is available, answer from memory, do not refuse" instruction. If results were already attached on the first pass and the model still asked for a search, the retry appends an explicit "the attached results do not answer this; do not ask for another search, answer from knowledge with one caveat" instruction instead of repeating the same prompt. A repeated marker after that or an empty reply falls back to the service-error text. The user-facing "no live search" prefix is suppressed exactly when the kept answer was generated with evidence (`kept_answer_with_evidence`, set only on successful generation passes) — a failed retry keeps the honest prefix on the first answer. When the first empty search line was already shown in the status bubble, a successful retry replaces "found nothing" with the actual found count instead of leaving both.

## Page reading

When a snippet is not enough, the model can call `read_page` with a URL. The bot fetches it through the proxy's `/read` route.

- The URL must have appeared in the person's message, in this turn's search results or in an already read page. A model-invented address is never fetched.
- The relay accepts public https names only, rejects IP literals, credentials, non-443 ports and private or special addresses after resolving both A and AAAA records, follows no redirects, accepts text/HTML/plain and caps the body at 2 MB. Python repeats the public-host check as a second line.
- The read deadline starts before DNS and races name resolution, so a hanging resolver answers 504 without reaching fetch. The checked answer is not pinned to the following connection, which leaves a narrow DNS-rebinding window (residual risk documented in [SECURITY.md](../SECURITY.md)).
- Extracted text (scripts and markup removed, `READ_PAGE_MAX_CHARS` kept) joins the prompt after the snippets, marked as untrusted page text. A failed read degrades to a snippet-only answer.
- `READ_PAGE_ENABLED=0` or an unconfigured proxy removes the tool entirely. Attempt and per-person shares are reserved synchronously before the first await, so parallel chats cannot exceed `READ_PAGE_USER_DAILY_LIMIT`; failure or cancellation refunds the personal share while the global attempt still protects relay traffic. A `401`/`404` from `/read` means the relay is on an older revision; the tool pauses itself for 30 minutes and returns without spending a planning call.
- With `READ_PAGE_AUTO=1` (default) the phase may read up to two top results without a model call, but only when snippets are thin, the relay is available, the phase has enough time left (12 seconds for the first page, 8 for the second) and the per-person quota allows it. `READ_PAGE_AUTO=0` restores the model-only behaviour.

Fan wikis (`fandom.com`, `wiki.gg`, `fextralife.com`, `wikia.com`) rank above ordinary web results when the query signals a wiki ask ("wiki", "fandom" and their translations); under a freshness need the wiki bonus applies only to dated pages, because an undated wiki page proves no freshness.
