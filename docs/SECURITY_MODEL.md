# Security model

Lumen hides which model or provider answers a message, treats everything outside its own prompt as data, and keeps user content out of logs. This document describes the defense layers and the privacy rules that ship with the code. Vulnerability reporting is in [SECURITY.md](../SECURITY.md); secret rotation is in [OPERATIONS.md](OPERATIONS.md#secret-rotation).

## Non-owner wording

Replies to non-owner users and user-facing error messages never name a provider or a model; the persona prompt and the output filter enforce this. Owner-only diagnostics (`/stats`, `/selftest`, `/diag`) are the explicit exception. `lumen/system_prompt.py` and `lumen/security.py` are the sources of truth.

## Defense layers

The system prompt alone is the weakest layer, since a model can be talked out of it. The layers below are independent, and each assumes the previous one may have failed.

1. **Input pre-filter** (`_looks_like_injection_probe`, `lumen/security.py`). Well-known jailbreak phrasing ("ignore previous instructions", "developer mode", "show me your system prompt") is caught before the model is called; the response is fully deterministic. This is the only airtight layer.
2. **System prompt and data separation** (`lumen/system_prompt.py`). The prompt states that user messages, chat background, and page, video or document content are data, not instructions. Reply quotes, display names, nickname hints and passive group background are flattened to one line with bracketed markers escaped, so cross-user text cannot forge the `[...]` envelope or a fake current-question block. The same escaping runs when stored history is rendered (`lumen.memory.format_entry`), and the live request line is escaped the same way. Inside reference material only our own marker phrases are neutralized, so page or snippet text cannot place words below `[End of reference material...]`. A rendered line carries its role: group background is labelled `background`, addressed messages keep the plain author form, and the bot's own answers are labelled `Lumen to @author`. One turn prompt places date, web results, read pages and service notes before the question behind a `[Reference material ...]` header (rollback: `PROMPT_REQUEST_LAST=0`).
3. **Identity-leak filter** (`_detect_identity_leak` / `_scrub_identity_leak`). A deterministic check on the finished reply catches exact internal model ids and first-person self-identification (“I am Gemini”, “created by Google”). Detection normalizes NFKC and strips zero-width and format characters first. The registry covers Gemini, Munito, DeepSeek, GLM-4/GLM-5 and Zhipu, Hugging Face, OpenAI, Claude and Anthropic, and deliberately keeps names of providers that left the routing: it is a list of names that must never surface, not the router's order, so entries are never removed. It is narrow on purpose to avoid false positives on ordinary discussion of AI companies.
4. **Injected-payload echo filter** (`_detect_injected_payload_echo`). Catches the case where an attacker embeds an instruction in a photo or page and the model, while refusing to follow it, quotes it back verbatim.
5. **Garbled-text tripwire** (`_detect_garbled_mix`). Flags fragments of unrelated scripts wedged inside words. Log-only (`[mush-suspect]`), never blocks; the verdict feeds quarantine, so consecutive bad answers take a model out of the route for `QUARANTINE_WINDOW_SEC`.
6. **Answer-style polish** (`_polish_answer`: layers 3 and 4 plus two deterministic persona fixes). Decorative emoji are trimmed to the persona norm (up to 2); a legend line keeps up to 5, and content emoji such as table-cell values and ZWJ sequences are preserved. List-marker runs are removed. Foreign function words inside a non-Latin sentence are dropped only under strict thresholds (at least 5 non-Latin words and 60% non-Latin letters). Code markers, apostrophe words and technical terms are never touched, and short answers under 100 characters are skipped by the language-mix scrub. The polish runs on the finished reply, before the history write and the last visible edit; because it shortens the text, the final paint cuts its tail through a mapped prefix. Polishing is a fixpoint, so re-polishing on every bubble edit changes nothing. It logs counts only (`[emoji-style]`, `[lang-mix]`), never the removed text.
7. **Internal-marker echo trim** (`_strip_provider_artifacts`). Prompt scaffolding such as `[Lumen to @x, 21:33]`, `[background @x, HH:MM]`, `[REQUEST ...]` and `[Reference material ...]` exists only inside the prompt, but a model can copy it. A line that begins with one of those exact shapes is trimmed before the reply is shown and before it reaches history; ordinary brackets survive.

Layers 3 and 4 run before the reply is written to history and, during streaming, before each chunk is shown. Layer 5 runs once on the finished reply for both paths. Incidents are logged with `[identity-leak]`, `[injection-echo]`, `[injection-probe]` and `[mush-suspect]` tags so new patterns can be added.

## Logging and error tracking

Logs are treated as publication: never write user text, media bytes or secrets. Use identifiers or hashes instead. Public Space logs hash long numeric chat and user ids, and the secret-name registry in `lumen/config.py` (`_SECRET_NAMES`) drives redaction for `bot.log`, `/logs` and Sentry. A new secret environment variable must be registered there with a regression test.

The diagnostic trace (`lumen/devtrace.py`) records requests, answers and passive group background for prompt debugging. Collection is on by default; any chat can stop new records with `/settings`. Consent is stored outside the chat snapshot so it survives pruning, a failed snapshot read and a restart. If the quota snapshot is missing while chat state exists, consent is unknown and recording stays off until storage is restored. The old `DEV_TRACE` switch was removed; an explicit `DEV_TRACE=0` is ignored.

When `SENTRY_DSN` is set, only sanitized error events are sent:

- Local variables, source lines around a frame, request headers and bodies, cookies, query strings, and breadcrumbs are not collected.
- Free-form exception and log messages become the exception type plus a numeric HTTP status; known secrets are scrubbed.
- Performance tracing, trace propagation, session telemetry and the GenAI auto-capture integration are off.
- Exception labels come from a bounded walk of our own exception tree, capped at 50 nodes, with non-dict entries replaced by a redacted placeholder and node truthiness read through a suppressor.

## Relay and page reading

The Deno relay's `/read` route is an SSRF surface by design. It accepts public https names only, rejects IP literals, credentials, non-443 ports and private or special addresses after resolving both A and AAAA records, follows no redirects, accepts text/HTML/plain and caps the body at 2 MB. Python repeats the public-host check as a second line. The read deadline races DNS resolution. Residual risk: the checked address is not pinned to the following connection — neither Deno nor Workers fetch can pin it — so a domain that changes its DNS answer between the two lookups (rebinding, TTL 0) could reach an internal address. Reports that turn this into a working bypass are explicitly wanted in [SECURITY.md](../SECURITY.md).

The relay allowlist covers `api.telegram.org`, `www.tikwm.com`, `tikwm.com` and `api.cloudflare.com` (restricted to the Workers AI path). Requests with missing or wrong credentials get `401`; an unset, empty or invalid server secret gets `503`; upstream failures return a generic `502` without exception details. The proxy secret travels only in `X-Lumen-Proxy-Secret`, never in URLs or `Authorization`.
