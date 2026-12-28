# Claude parity reference

A compact reference for Claude behavior that informs Lumen's interface and
prompt, followed by the current parity matrix. The goal is not to clone a
different product, but to make deliberate choices about tone, tools, progress
disclosure and honesty.

## Reference behavior

### Web search

Claude's web search tool is versioned and configurable with limits such as
`max_uses`, domain allow/block lists and an approximate user location. Results
arrive with URLs, titles, page ages and encrypted content; citation fields are
separate from billing. Tool errors can arrive inside an HTTP 200 response, while
an empty result is represented by empty content rather than an error. Long turns
may pause and continue with the same message and tool set.

Claude searches for current events, prices, rates, balances, statistics,
organizations, people, products and explicit search requests. It does not search
for stable facts, mathematics, science, code, creative work, supplied material or
greetings; the system prompt controls this decision. Typical single-fact queries
use one to three searches, while comparative or multi-entity research can use
many more. Dynamic filtering lets the model run code over results before they
enter context, improving accuracy and reducing input tokens.

Implications for Lumen:

- Search caps should leave room for one to three searches on fresh questions and
  must be enforced in code as well as prompted.
- Citations are claim-tied in Claude (inline citations at the sentence or clause
  plus source links); Lumen links the source name at the end of a sentence or clause
  and keeps a compact Sources block at the end with exact article URLs, adapted to
  Telegram layout limits.
- URL provenance is strict in both systems: the model may read only URLs already
  present in approved context, not URLs it invented.
- A failing search source must not discard the rest of the search block.
- A follow-up about a concrete topic ("what is happening today?") stays on that topic;
  empty or unrelated results are reported as unverified instead of answered from memory
  or replaced by an unrelated world-news roundup.

### Page reading

Claude's web fetch tool has configurable versions, no default usage cap, optional
content-token truncation, citations off by default and support for text, HTML and
PDF without JavaScript rendering. Domain allow/block lists apply to the domain
only. URL provenance is checked against user input, client tool results and
previous server-side search/read results. Reading a page is charged in tokens,
not a separate surcharge.

Lumen reads pages through a guarded relay route: public HTTPS hosts only,
resolved-address checks, no redirects, text-only responses, a body cap and a
deadline. URL provenance matches Claude's rule, and any failure falls back to
search snippets. Text from a page is treated as untrusted data, never as
instructions.

### Effort and thinking

Claude exposes effort as a behavioral control with levels such as
`low`/`medium`/`high`/`xhigh`/`max` depending on the model. Effort affects
thinking and tool use; it is not a strict token budget and does not by itself
set visible answer length. Thinking UI shows an indicator and an expandable
summary, not raw chain-of-thought.

Lumen maps message signals to a bounded effort level, defaults to a balanced
level, and raises effort for corrections or long tasks. Effort is not used to
control response length; the prompt does that. The Gemini reserve uses a
dedicated search chain for freshness questions and the general heavy chain otherwise.

### Images and documents

Claude accepts images and PDFs with size and count limits, keeps the API
stateless by having the client resend history, and lets the model refer to
earlier images without re-uploading them. PDF pages carry both text and an image
representation and support citations.

Lumen stores recently used Telegram `file_id` references rather than image
bytes and re-attaches recent photos when the conversation refers to them. PDFs
and documents go through Gemini when supported. Telegram's own limits and the
provider's multimodal limits determine the effective caps.

### Interruption and progress

Claude shows a thinking indicator with elapsed time, a collapsed summary block,
and lets the person interrupt a running response. Lumen mirrors the useful parts:
a live status bubble with phases, a timer, a collapsed "Thought for N seconds"
line on completion when a real early stage (search/media/link/video) created the
bubble, and a Stop control in private chats and groups. Plain answers without an
early stage keep the live indicator but no final activity line; waits under one
second never print "Thought for 0 seconds", matching Claude's current behavior.
A partial answer stays visible and can be continued.

## Parity matrix

| Area | Claude | Lumen | Status |
|---|---|---|---|
| Identity | Names itself and declines provider disclosure | Same, with deterministic input/output leak filters | Covered |
| Tone | Direct, warm, concise, low hedging | Prompt and deterministic polish enforce the same target | Covered, judged by persona corpus |
| Search decision | Model decides from question class; prompt-controlled | Freshness regex + model agent loop + `[[SEARCH]]` marker | Covered; architecture differs |
| Search citations | Inline citations tied to claims | Source name linked at the claim plus an end-of-answer Sources block with 1-3 exact links | Adapted to Telegram |
| Page reading | Built-in tool with provenance | Guarded relay with provenance and bounded output | Covered |
| Tool-use progress | Thinking/status indicator | Status bubble, timer, search phases, Stop control | Covered |
| Effort control | Explicit levels, model-dependent | Heuristic and per-message effort mapping | Covered |
| Interruptions | Stop a running turn | `/stop` and stop button, partial answer kept | Covered |
| Images | Native vision on recent history | Vision on current and sampled recent photos | Covered with tighter context budget |
| PDFs | Direct document input | Gemini document input where available | Covered where provider supports it |
| Formatting | Markdown/LaTeX | Telegram HTML/Rich Messages with LaTeX conversion | Adapted to Telegram |
| Streaming | SSE | Provider SSE plus paced Telegram edits | Covered |
| Voice | Voice mode in Claude apps | TTS and voice-note transcription | Adapted to Telegram |
| Memory | Conversation context and project memory | Per-chat history plus rolling summary | Bounded by storage design |

Open parity work is tracked by the persona evaluation and the feature docs rather
than frozen measurement snapshots. Any change to prompt rules, search policy or
formatting should update this matrix when it changes a capability, and should be
checked against the deterministic tests plus a manual smoke run.
