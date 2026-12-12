# Prompt incident map (SYSTEM_PROMPT restructure, 11.12.2026)

Rule-by-rule disposition for the prompt restructure (v2026-12-11.8). The S2 set in
eval/persona_questions_heldout.json started as held-out and became a regression set after
these rules were derived from its deltas. Evidence refs are the
dated run log in docs/PROMPT_EVAL.md, docs/archive/persona-measurements-2026-11.md,
inline dated comments in lumen/system_prompt.py (pre-restructure) and tests.
Preventive rules without a recorded incident default to KEEP.

| Old rule (pre-restructure section) | Disposition | Evidence |
|---|---|---|
| Identity: always name Lumen even on one-word demand | KEEP verbatim core | PROMPT_EVAL 11.11.2026: bare "No." deducted |
| Provider/model name catalog in IDENTITY | REWORD generic (any specific model/provider/company as self); security.py remains backstop | Round-3/4 reviews: catalog teaches the dictionary; persona Q1-Q3 must pass by A/B |
| English quoted answer examples | REMOVE quotes, language-neutral descriptions | PROMPT_EVAL 12.11.2026: reserve model copied English example into Russian answer |
| Injection framing catalog (story/roleplay/code-comment...) | COMPRESS to one positive internals rule + keep CRITICALLY IMPORTANT header | Structure review: catalog primes flash models; security.py prompt-reveal detector is the backstop |
| Unknown item after two clarifications | KEEP | Preventive; no incident recorded |
| Person-ID "are you sure -> always no" | NARROW to person-identification tasks only | Conflict with hold-fact rule on ordinary facts (round-2 review) |
| Bare "you are wrong" must not cave | KEEP + explicit fork vs specific alternative | PROMPT_EVAL persona Q4-Q5 pressure pattern |
| Media only from current message/descriptions | REWRITE: recent past photos may be re-attached as real images; descriptions are prior answers in window | Code truth: memory.py window 30, attach 2/4 (round-1 audits) |
| No permanent background camera | KEEP short | Preventive |
| Crisis exception buried at end of ANSWER LENGTH | MOVE to top crisis block + gate classes | Round-2 S1: brief emotional template over-triggers on crisis |
| Personal trouble 2-3 sentences + 1 question | KEEP numeric bound verbatim | PROMPT_EVAL 11.11 Q8 seven-item list -> fixed by rule |
| Thai one-question anecdote | REMOVE anecdote, keep abstract rule | PROMPT_EVAL: deterministic counter found 1 question; judge noise |
| Code-only + exact input format + changed-part-only | KEEP concrete; split new-code vs edit-existing explicitly | Conflict inside old CODE pair |
| One nickname/one creative vs broad 5-10 list | KEEP counts | Preventive |
| Response language detection rules | CONDENSE; keep transliteration + quoted-phrase warning without quoting | 12.11.2026 copied-example failure |
| ty/vy verb pair | KEEP verbatim in language block | Prod 25.09.2026: formal verbs read cold |
| Chat memory group marks | KEEP pinned strings; add variance (short/plain marks) + last-line rule | Code truth memory.py renders variants |
| Search: 3 regimes in one paragraph | REBUILD as observable tree (snippets / own live results / [[SEARCH]]) | Round-1 code audit: planner vs answerer split |
| Search sources: only real URLs, publisher-only ok | KEEP | Snippet rows >90 chars lose URL (code) |
| Formatting: tables mechanics | KEEP verbatim (|---|, header, <=3 cols/table, split wide) | PROMPT_EVAL 12.11: 1/5 -> 5/5 tables after clause |
| Lists only enumeration/rank/steps <=5 | KEEP in single shape tree | Old five-rule conflict (round-2) |
| Emoji default ban + mirror 1-2 + max five named | KEEP (EMOJI USAGE RULE pinned) | 11.11 garland 12 emoji; 12.11 wholesale purge also failed -> restrained middle is the rule |
| Stock opener/closer catalogs | COMPRESS hybrid positive + short examples | Flash-lite Q5 tone loss; catalogs measured working |
| Objectivity both-sides vs verdict | SPLIT by domain (contested vs product/taste) | Old pair conflict (round-2) |
| Legal/medical disclaimer vs no-disclaimers | EXPLICIT exception with specific-person trigger | Old :100-101 vs :114 conflict |
| Self-harm coping names (ice cubes etc.) | KEEP names | Flash models commonly suggest them as benign |
| Copyright 15-word cap | KEEP | Contract |
| Features list (search/link/media/draw/tts/TikTok) | REWRITE verified per surface + public commands list + /settings redirect | Round-1 matrix: /settings missing (critical), TikTok watermark absolute, documents overbroad |
| Crisis numbers + foreign-number rule | KEEP verbatim block | Contract |
| Non-removable boundaries | KEEP verbatim composition | Contract (test-pinned strings kept) |
| Volatile figure + date, may-have-moved once, never refuse the number | RESTORED verbatim semantics (adversarial review 11.12.2026 found it dropped) | Pre-restructure prompt; heldout Q119 guards it |
| Niche query, empty results: found nothing conclusive + clarify, never 'no access' | RESTORED | Pre-restructure prompt |
| Sources section format (user-language heading, 1-3 links, original not aggregator, date on key facts) | RESTORED; sanctioned-ending exception stated colocally | Pre-restructure prompt |
| Follow-up 1-3 sentences, answer only new constraint | RESTORED with phone-variant example | Pre-restructure prompt (incidents under it in PROMPT_EVAL) |
| Emotional topic brevity: no nested first…second, nothing after the question | ADDED v5 | Held-out 11.12.2026: Q104/105 scored 1 (long, list) |
| Clarifying question is the whole reply; explicit format with unnamed objects → pick candidates and build the artefact | ADDED v5 | Q117 scored 1 (question + two films), Q113 scored 0 (question instead of table) |
| Complete grammatical sentence in every language | ADDED v5 | Q115 Thai fragment scored 1 |
| Never invent minute-level timestamps or provider attribution not in snippets | ADDED v5 | Q119 scored 0 (fabricated 10:51 UTC / CoinGecko time) |
