# Lumen UI redesign — requirements analysis

Date: 2026-12-08
Stage: Requirements analysis (research only — no code changed, no commit, no branch)
Author: Requirements analysis agent
Archived: 2026-12-09, after the work shipped. [§10](#10-how-the-open-decisions-landed) records which
recommendations were taken and which were overridden.

---

## 0. Read this first — the assigned checkout is stale

The task was scoped against `C:\Dev\lumen` on `main` at `bf5a5d9`. That checkout **does not
contain the state the owner is looking at**.

| Fact | Value |
|---|---|
| Local `main` HEAD | `bf5a5d9` (merge of PR #69 `agent/settings-privacy-hotfix`) |
| `origin/main` | `a7c73ca` (merge of PR #62) |
| `git merge-base --is-ancestor HEAD origin/main` | **YES** — local `main` is an ancestor |
| `git rev-list --left-right --count origin/main...HEAD` | `64  0` — `origin/main` is **64 commits ahead**, local is 0 ahead |
| Working tree | clean |

Commit `732d62c` *"Настройки в стиле Claude: язык, память и приватность"* (2026-12-06) is
**already merged into `origin/main`** and is **not** an ancestor of `bf5a5d9`. Its own message
states: language moved from `/lang` into `/settings`, memory pause/reset added, privacy split into
its own screen, settings texts rewritten in 25 languages, start text and command menu updated to
five commands, `/lang` kept as a one-release redirect.

**Consequence for this document.** Every file/line reference below is against
**`origin/main` = `a7c73ca`**, which is what the owner's bot actually serves and what his
screenshot shows. The local checkout at `bf5a5d9` still has the *old* single-switch `/settings`
(`lumen/commands.py:2309-2334` on that commit) and would have produced a completely different
analysis. I did not switch checkouts; I read `origin/main` read-only via `git show` / `git archive`
into a temp directory.

**Owner request status against `origin/main`:**

| # | Owner ask | Status on `origin/main` |
|---|---|---|
| 1 | Redesign `/settings` Claude-style | **Largely already done** (`lumen/commands.py:2240-2498`). Remaining deltas are in §4. |
| 2 | Delete `/lang` completely | **Not done** — `/lang` survives as a redirect handler (`bot.py:1193-1194`, `lumen/commands.py:2501-2545`). This is the main real work. |
| 3 | Redesign the language picker | **Already done** (`_settings_lang_view`, `lumen/commands.py:2272-2290`). Deltas in §4.4. |
| 4 | Audit the whole interface | **Open** — §5. |

**Blocker for the implementation stage:** the implementation must be based on `origin/main`
(`a7c73ca`), not on the local `main`. Per `AGENTS.md` ("Git and shared worktrees") the agent must
not move the checkout itself, and must work in an `agent/<topic>` branch or isolated worktree.
The owner has to say which base to use.

Related stale-worktree note: `C:/Dev/lumen/.qoder/worktrees/settings-claude` (`310bfe3`) is an
ancestor of `origin/main` and contains the already-merged `732d62c`. There is nothing left to
salvage from it; a new branch off `origin/main` is the correct base.

---

## 1. Verified current-state map

All paths relative to repo root; line numbers against `origin/main` (`a7c73ca`).

### 1.1 Entrypoints and registration

| Surface | Where | Notes |
|---|---|---|
| Composition root | `bot.py` (1878 lines) | FastAPI + aiogram webhook process |
| `/start`, `/help` | `bot.py:1186` → `lumen_commands.cmd_start` | Both aliases point at the same handler |
| `/draw` | `bot.py:1187` → `cmd_draw` | `draw:more` callback at `bot.py:1188` |
| `/tts` | `bot.py:1189` → `chat_locked(cmd_tts)` | |
| `/reset` | `bot.py:1190` → `chat_locked(cmd_reset)` | |
| `/stop` | `bot.py:1191` → `cmd_stop`; `stop:` callback `bot.py:1192` | **Not** in the `/` menu |
| `/lang` | `bot.py:1193` → `cmd_lang_moved`; `lang:` callback `bot.py:1194` | **Not** in the `/` menu; redirect only |
| `/settings` | `bot.py:1195` → `cmd_settings`; `settings:` callback `bot.py:1196` | |
| Owner-only | `bot.py:1197-1202` — `/logs`, `/stats`, `/selftest`, `/ban`, `/unban`, `/banlist` | Not in the `/` menu |
| `pick:` callbacks | `bot.py:1203` → `handle_pick_callback` | Clarification buttons |
| Catch-all | `handle_message` (last `msg` handler) | See golden order below |

Registration order is a frozen contract: `tests/test_routing_golden.py:11-31` (`GOLDEN`) asserts
the exact `dp` handler sequence, including `("msg", "cmd_lang_moved")` at line 17 and
`("cb", "handle_lang_moved_callback")` at line 28.

### 1.2 The `/` command menu and bot profile

Registered on every startup from `lumen/lang.py`, per `docs/ARCHITECTURE.md:52`:

- Default scope: `bot.py:1531-1535` — **five** commands: `start`, `draw`, `tts`, `reset`, `settings`.
- Per-locale scopes: `bot.py:1542-1546`, driven by `bot.COMMAND_LOCALES`.
- `COMMAND_LOCALES` excludes `fil` (no ISO 639-1 code; production 400) — asserted at
  `tests/test_bot_commands.py:4387-4391`.
- Profile fields: `bot.py:1350-1353` (`profile_name`/`profile_short`/`profile_description`) via
  `set_my_name` / `set_my_short_description` / `set_my_description`.

`/lang` is **already absent** from the command menu. It survives only as a live handler.

### 1.3 `/settings` (the surface the owner complained about)

| Piece | Location |
|---|---|
| Panel builder | `lumen/commands.py:2250-2269` `_settings_view` |
| Language screen | `lumen/commands.py:2272-2290` `_settings_lang_view` |
| Memory screen | `lumen/commands.py:2293-2310` `_settings_memory_view` |
| Memory-reset confirm | `lumen/commands.py:2313-2323` `_settings_memory_reset_view` |
| Privacy screen | `lumen/commands.py:2326-2352` `_settings_privacy_view` |
| 48 h edit guard | `lumen/commands.py:2355-2362` `_settings_edit_expired` |
| Edit-in-place sender | `lumen/commands.py:2365-2374` `_settings_show` |
| Command handler | `lumen/commands.py:2382-2394` `cmd_settings` |
| Callback router | `lumen/commands.py:2397-2498` `handle_settings_callback` |
| `/lang` redirect | `lumen/commands.py:2501-2519` `cmd_lang_moved` |
| `lang:` legacy callback | `lumen/commands.py:2522-2545` `handle_lang_moved_callback` |

Rendered shape today (RU, `lang=ru`, memory on):

```
Настройки
[ Язык: Русский › ]
[ Память: включена › ]
[ Приватность › ]
```

Sub-screens each end with a `Назад` button (`settings_back`) wired to `settings:open`
(`_SETTINGS_BACK`, `lumen/commands.py:2243`), except the memory-reset confirm, whose back goes to
`settings:mem` (`lumen/commands.py:2321`).

### 1.4 i18n mechanism and the parity obligation

- `lumen/lang.py` (4116 lines). `SUPPORTED_LANGS` (line 11) is a **25-tuple**, sorted by code:
  `ar be bn de en es fa fil fr hi id it kk ms nl pl pt ru th tr uk ur uz vi zu`.
- `LANG_NAMES` (lines 14-40) holds **native** names — no flags, by design (comment at line 13).
- `DEFAULT_LANG = "en"` (line 42). `normalize_lang` (lines 45-54) maps anything unknown to `en`.
- Storage: `STRINGS` (line 59 onward) holds the **six core** languages
  (`be en es kk ru uk`); the other **19** live in `LANG_PACKS` as additive diffs.
- Lookup: `t(lang, key, **kwargs)` at `lumen/lang.py:3847`. Resolution order is
  `LANG_PACKS[lang][key] → STRINGS[key][lang] → STRINGS[key]["en"] → key`.
- `start_text` is post-processed with `_START_EXAMPLES` (`lumen/lang.py:3785`, applied at 3866-3868).

**Parity obligation for any new or changed string** — enforced by
`tests/test_bot_commands.py:3744` `test_lang_table_covers_all_keys_in_all_languages`:

1. Every key in `STRINGS` must have an **explicit** translation for **all 25** languages
   (`assert explicit`); the English fallback no longer hides gaps.
2. `set(LANG_NAMES) == set(SUPPORTED_LANGS)`; `SUPPORTED_LANGS` must stay sorted.
3. Value must not equal the key; no soft hyphen (`\u00ad`).
4. No Cyrillic outside `ru/uk/be/kk`; no CJK anywhere.
5. A non-`en` value byte-identical to the `en` value is rejected as an untranslated duplicate,
   except the allow-list (`selftest_header`/`fil`, `inline_answer_title` for all non-`en`,
   `profile_name`).
6. **Placeholder sets must match the English text exactly** for every language.
7. `pick_texts` must return 4 options and a template containing `{original}` and `{choice}`
   for all 5 scenarios in all 25 languages.
8. Separately, `test_settings_alerts_fit_telegram_limit`
   (`tests/test_bot_commands.py:4267-4273`) caps `settings_deny`, `settings_unavailable`,
   `settings_save_failed` at **200 characters** in every language.

So: **any new settings string costs 25 translations, and a new placeholder must be added to the
English string and all 25 packs in the same change.**

### 1.5 State and defaults

| Concern | Accessor | Default |
|---|---|---|
| Chat language | `lumen/chat_state.py:2495-2501` `_chat_lang`; `:2510-2520` `_peek_chat_lang` | `DEFAULT_LANG` = `"en"` |
| Localized string, no side effects | `lumen/chat_state.py:2523-2525` `_t_no_create` | — |
| Memory flag | `lumen/chat_state.py:2528-2536` `_memory_enabled` | `True` (`memory_enabled` absent ⇒ on) |
| Memory pause/resume | `lumen/chat_state.py:2547-2555` `_set_memory_enabled` | bumps `memory_epoch` on pause |
| Memory reset | `lumen/chat_state.py:2557-2566` `_reset_memory_summary` | clears summary + pending, keeps history |
| Diagnostic consent | `lumen/chat_state.py:2305-2316`, `:2428` | outside chat state |
| Group privilege gate | `lumen/chat_state.py:2726` `_is_privileged_in_chat` | admin / creator / bot owner |

**The language default is the important one.** `_chat_lang` reads `state["lang"]` and falls back to
`"en"`. Nothing in the bot seeds `lang` from Telegram's `from_user.language_code`. A Russian-speaking
new user therefore receives **English** system messages until he finds `/settings → Язык`.

There *is* a precedent for client-language detection elsewhere in the codebase:
`lumen/message_core.py:126-139` `_media_prompt_lang` reads `from_user.language_code`, takes the base
subtag, and returns it only if it is in `LANG_NAMES` (deliberately *not* via `normalize_lang`,
which would impose English on an unsupported `sv-SE`). That helper is the model to reuse.

### 1.6 Rate limits on the settings surface

`lumen/limits.py`:

- `RATE_LIMIT_MAX_REQUESTS` default 5, `RATE_LIMIT_WINDOW_SEC` default 30 (lines 40-41).
- `_check_and_register_settings_rate_limit` (line 100) — mutations, 5 per 30 s.
- `_check_and_register_settings_view_rate_limit` (line 105) — navigation,
  `SETTINGS_VIEW_MAX_REQUESTS = 15` (line 48) per 30 s.

`/settings` is deliberately outside the chat lock (`AGENTS.md`, "High-risk invariants"); it keeps
its own quota write lock.

### 1.7 Other user-facing surfaces

| Surface | Where |
|---|---|
| Status / thinking / progress | `lumen/status.py` — `✻ Думал N с`, `✓ <stage>`, `· <host>` sources, expandable blockquote (`:250-300`) |
| Streaming controls | `lumen/streaming.py` |
| Model/quota errors | `lumen/errors.py:118-159` (`_model_error_text`, `_or_error_msg`) |
| Reply-thread policy for answers | `lumen/rich.py:100-111` `_answer_sender` |
| Group wake word | `bot.py:210-222`, `lumen/message_parse.py:179-191` |
| TikTok flow | `lumen/tiktok_flow.py` |

---

## 2. The "stray label above the message text" — reproduced mechanism

The owner's screenshot shows an unexplained label above the `/settings` panel text. **I found a
mechanism that produces exactly that, and it is a real inconsistency in the codebase.**

`cmd_settings` sends the panel with `message.reply`:

```python
# lumen/commands.py:2394
await lumen_transport._tg_call(message.reply, text, reply_markup=markup)
```

In aiogram 3, `Message.reply` is one of the `reply_*` shortcuts; it attaches `reply_parameters`
targeting the source message. `Message.answer` does not — it is the plain `SendMessage` shortcut
with `reply_parameters: ReplyParameters | None = None` (verified against
[aiogram `Message.answer` source](https://github.com/aiogram/aiogram/blob/dev-3.x/aiogram/types/message.py)
via Context7). Telegram renders a message sent with `reply_parameters` with a **reply header** — the
quoted original message and its author — *above* the message text. For `/settings` that header is the
owner's own `/settings` command.

The rest of the bot already avoids this on purpose. `lumen/rich.py:100-111` `_answer_sender`
returns `bot.send_message(chat_id=...)` in **private** chats and only falls back to `message.reply`
in groups, with the comment that the bot should not "receive a reply (previous behavior)". So every
AI answer in a DM is a clean message, and the settings panel is the odd one out.

**Every command handler that still uses `message.reply` in a private chat:**

| Line | Handler | String |
|---|---|---|
| `lumen/commands.py:82` | `cmd_start` (`/start`, `/help`) | `start_text` |
| `lumen/commands.py:2193` | `cmd_reset` (deny path) | `reset_deny` |
| `lumen/commands.py:2236` | `cmd_reset` (success) | `reset_done` |
| `lumen/commands.py:2390` | `cmd_settings` (rate-limited) | `rate_limited` |
| `lumen/commands.py:2394` | `cmd_settings` (panel) | `settings_title` |
| `lumen/commands.py:2518` | `cmd_lang_moved` | `lang_moved` |

`_settings_show`'s expired-message fallback (`lumen/commands.py:2372-2374`) already prefers
`message.answer` over `message.reply`, so the in-place edit path is clean.

**Confidence.** High that this is the label. I could not drive the live bot (forbidden by
`AGENTS.md`), so I cannot exclude a second, unrelated cause — e.g. a Telegram client rendering a
`reply_to_message` differently, or the owner having typed `/settings` as a reply to an earlier bot
message. The fix is cheap and safe either way, and it removes the most probable cause.

**Proposed fix.** Route the settings panel (and `/start`, `/reset`) through the existing
`lumen_rich._answer_sender` convention: plain `send_message` in private chats, `reply` only in
groups where threading is wanted. Keep the group behaviour unchanged.

---

## 3. Claude reference findings and their Telegram translation

### 3.1 Sources actually read

| # | Source | Date on page | What I took from it |
|---|---|---|---|
| S1 | [Use Claude's chat search and memory to build on previous context](https://support.claude.com/en/articles/11817273-use-claude-s-chat-search-and-memory-to-build-on-previous-context) — Anthropic Help Center | updated 2026-12-04 | Settings path, memory toggles, Pause/Reset semantics, "Manage" + Topics |
| S2 | [How to use Claude in your preferred language](https://support.claude.com/en/articles/10769299-how-to-use-claude-in-your-preferred-language) | 2026-10-23 | Language section location, supported list, the "replies follow your language" note |
| S3 | [Customizing your appearance settings](https://support.claude.com/en/articles/8887527-customizing-your-appearance-settings) | updated 2026-12-03 | Appearance controls: Theme, Interface font, Response font |
| S4 | [How to Check Claude Memory (2026)](https://christopheralarcon.com/blog/claude-memory) — third-party, with a dated screenshot of the settings nav | 2026-11-13 | The settings left-nav section list and its order |
| S5 | [Telegram Bot API](https://core.telegram.org/bots/api) | Bot API 10.5, 2026-11-22 | `callback_data` 1-64 bytes; `sendMessage.text` 1-4096 chars; `answerCallbackQuery.text` 0-200 chars; `editMessageText` note; the "always call answerCallbackQuery" note |

`support.claude.com` **was reachable from this machine** — the geo-block noted in the task applies
to `platform.claude.com` / `docs.claude.com`, not to the Help Center. No Wayback fallback was needed.

### 3.2 What Claude's settings actually look like

**Navigation (S4, screenshot of a real account, 2026-11-13).** Settings is a full page with a left
nav listing sections in this order:
`Account, Billing, Usage, Appearance, Your Claude, Capabilities, Notifications, Privacy, Wellbeing,
Customize, Code`. Sections are flat, one level deep, no nested trees.

**Row pattern.** Each row is a label on the left, the current value on the right, and an affordance
(toggle, chevron, or button). This is the load-bearing pattern: **the current value is always
visible on the row**, not only after you open the row.

**Memory (S1, primary source).** Lives at **Settings > Your Claude**
(`claude.ai/settings/personalization`); older layout: **Settings > Memory**. Three toggles sit above
the memory list:

- **Search and reference chats**
- **Generate memory from chats**
- **Include sensitive topics in memory** (off by default)

Turning memory off does **not** immediately destroy anything — it offers two named options:

- **Pause memory** — "Claude keeps its existing memory … but won't use memory or make new memories."
- **Reset memory** — "Permanently deletes all memories including project memories. Once you select
  this option and click 'Reset memory,' this cannot be undone."

Reading/editing the saved content is a separate action: **Manage** next to **Your memory**, opening
a list under **Topics**, each with an edit icon and **Delete**.

**Language (S2, primary source).** Path: click the profile icon in the lower-left corner → the
**"Language" section** → choose a language → *"The interface will update automatically."* Eleven
languages, listed in the article in English names (English, French, German, Hindi, Indonesian,
Italian, Japanese, Korean, Portuguese (Brazilian), Spanish (Latin America), Spanish (Spain)).
The article carries an explicit reassurance: *"Even if you've changed your language settings, you
can still chat with Claude in any language. Claude will converse with you in the language you use."*
Voice has a **separate** language setting under **Settings > Capabilities → Voice > Spoken language**.

**Appearance (S3, primary source).** **Settings > Appearance** (older: Settings > General):

- **Theme**: System, Light, Dark
- **Interface font**: Default, Anthropic Sans, System, OpenDyslexic, Atkinson Hyperlegible Next
- **Response font**: Match interface, Anthropic Serif

**What I did not verify and will not describe:** the exact in-app rendering of the language picker
(dropdown vs modal, whether labels are native or English in the product itself — S2 lists English
names but that is a help article, not the UI), the Privacy section's contents, and any
confirmation dialogs beyond the memory Reset wording above. Two settings layouts are in
circulation (a "General tab" and a left-nav); S1/S2/S3 all describe both, so I only assert what
they state.

### 3.3 Telegram feasibility translation

Hard limits, from S5:

| Limit | Value | Source line in the fetched API page |
|---|---|---|
| `InlineKeyboardButton.callback_data` | **1-64 bytes** | "Data to be sent in a callback query to the bot when the button is pressed, 1-64 bytes" |
| `sendMessage.text` | **1-4096 characters after entities parsing** | "Text of the message to be sent, 1-4096 characters after entities parsing" |
| `editMessageText.text` | 1-4096 characters after entity parsing | |
| `answerCallbackQuery.text` | **0-200 characters** | "Text of the notification. If not specified, nothing will be shown to the user, 0-200 characters." |
| Callback progress bar | must always be answered | "After the user presses a callback button, Telegram clients will display a progress bar until you call answerCallbackQuery." |
| `InlineKeyboardButton.text` | **no documented length limit** | — |

| Claude pattern | Telegram-native equivalent | Feasible? |
|---|---|---|
| Left nav of sections | Flat inline keyboard; one button per section, one level deep | **Yes** — already the model in `_settings_view` |
| Row = label + current value + chevron | Button text `Label: value ›` | **Yes** — already used for Language and Memory; **missing on Privacy** |
| Toggle switch | Two-state action button whose label names the *opposite* action ("Приостановить" / "Возобновить"), state shown in the body | **Yes** — already used on the memory screen. A real toggle widget is **unreachable**: Telegram has no switch control in inline keyboards |
| Section headers / small grey captions | Blank line + bold first line in the message body | **Partial** — Telegram has no in-keyboard headers. A non-interactive "header button" is possible but looks like a dead button; avoid |
| Destructive action confirm ("cannot be undone") | Separate confirm screen with the warning in the body and the destructive button repeated | **Yes** — already implemented at `_settings_memory_reset_view` |
| "The interface will update automatically" | Re-render the screen in the new language via `editMessageText` | **Yes** — already implemented |
| Theme / Interface font / Response font | — | **Unreachable.** Telegram owns theme and fonts; a bot cannot change them. Do not add an "Appearance" section |
| Privacy section as a page | Sub-screen with a note + explicit action button | **Yes** — already implemented |
| Left-nav "Account / Billing / Usage" | — | **Unreachable / not applicable.** Lumen has no accounts, billing or usage UI |
| Modal dialog with a Close (X) | A `Закрыть` button that deletes the panel message | **Yes** — Telegram-native, and Claude has no equivalent because its settings are a page, not a message |
| Dropdown list of 11 languages | Grid of inline buttons | **Yes**, with the caveat below |

**Grid width caveat.** Telegram documents no button-text limit, but long labels wrap or truncate in
clients. Two of the 25 native names are long (`Bahasa Indonesia`, `Bahasa Melayu`). A 3-column grid
would truncate them on a phone. Keep 2 columns.

---

## 4. Redesign specification

Base: `origin/main` (`a7c73ca`). Everything here is additive to the existing
`lumen/commands.py:2240-2498` implementation, not a rewrite.

### 4.1 Decisions and their justification

| Decision | Call | Why |
|---|---|---|
| Section grouping | **No headers.** Flat list, ordered Language → Memory → Privacy | Only three items; headers would be noise. The order mirrors Claude's (Appearance → Your Claude → Privacy). Revisit only when a 4th row appears |
| Current value on rows | **Every row shows its value**, including Privacy | Claude's row pattern (S4). Today Privacy is the only row without one — the visible inconsistency in the owner's screenshot |
| Navigation model | One level deep; every sub-screen ends with `Назад` → `settings:open` | Matches Claude's flat sections; already implemented |
| Edit in place vs new message | **Edit in place** (`editMessageText`), re-send only when the API refuses | Already implemented at `_settings_show`; avoids panel spam in groups |
| Back behaviour | `Назад` returns to the root panel, **except** from the memory-reset confirm, which returns to the Memory screen | The confirm is a child of Memory, not of the root. Already correct |
| Close button | **Add `Закрыть`** on the root panel only | Telegram panels are messages that persist forever; Claude needs no close because its settings are a page. Sub-screens keep only `Назад` to avoid two competing exits |
| Emoji | **None.** `›` and `✓` only | Existing rule at `lumen/commands.py:2241`; the owner's aesthetic is plain |
| Value separator | `Label: value ›` | Claude puts the value on the right; Telegram cannot right-align inside a button |
| Destructive confirm | Keep the existing two-step confirm screen | Already matches Claude's "cannot be undone" wording |

### 4.2 Root panel

**Text**

| Key | RU | EN |
|---|---|---|
| `settings_title` (existing, unchanged) | `Настройки` | `Settings` |
| `settings_subtitle` (**new**) | `Язык, память и приватность.` | `Language, memory and privacy.` |

Rendered:

```
Настройки

Язык, память и приватность.
```

**Buttons**

| Row | Label (RU) | Label (EN) | `callback_data` | Bytes |
|---|---|---|---|---|
| 1 | `Язык: Русский ›` | `Language: English ›` | `settings:lang` | 13 |
| 2 | `Память: включена ›` | `Memory: on ›` | `settings:mem` | 12 |
| 3 | `Приватность: диагностика включена ›` | `Privacy: diagnostic data on ›` | `settings:privacy` | 16 |
| 4 | `Закрыть` | `Close` | `settings:close` | 14 |

**Changes required**

- `settings_row_privacy` currently renders a bare `Приватность` / `Privacy`
  (`lumen/lang.py:975`, used at `lumen/commands.py:2264-2267`). Split it:
  - keep `settings_row_privacy` as the **screen title** (it is already reused as the title at
    `lumen/commands.py:2327`);
  - add `settings_row_privacy_on` / `settings_row_privacy_off` with a `{current}`-free literal
    value, matching the existing `settings_row_memory_on` / `settings_row_memory_off` pattern.
  - Reuse the existing `settings_data_on` / `settings_data_off` wording
    (`Диагностика: включена` / `Диагностика: выключена`) rather than inventing a third phrasing —
    but those keys are full sentences used in the privacy body, so the row needs its own short
    form. **Use new keys**, do not overload.
- Add `settings_subtitle`, `settings_close` — 25 translations each, placeholders must match EN.
- `settings:close` handler: answer the callback query, then delete the panel message. If deletion
  fails (no delete rights in a group), fall back to `editMessageText` with the text
  `Настройки закрыты.` / `Settings closed.` and an empty keyboard. New key `settings_closed`.
  `settings:close` must be routed in the **view** branch of `handle_settings_callback`
  (`lumen/commands.py:2420`) so it uses the wider 15/30 s window and needs no privilege check —
  anyone may dismiss a panel they can see.

**Privacy row value source.** Use `lumen_chat_state._collection_enabled(chat.id)`
(`lumen/chat_state.py:2314`) and `lumen_chat_state._collection_settings_available()`
(`:2305`) exactly as `_settings_privacy_view` already does at `lumen/commands.py:2328-2334`. When
collection is unavailable, show the `off` wording.

### 4.3 Memory screen

**No change to structure.** It already matches Claude (S1): a note, a Pause/Resume action, a
destructive Reset with its own confirm screen, and Back.

One copy addition is worth making: Claude's reset warning is explicit that it "cannot be undone".
`settings_memory_reset_confirm` (RU) already says `Сохранённая сводка будет удалена безвозвратно.
История чата останется.` — "безвозвратно" covers it. **Leave as is.**

### 4.4 Language screen

**Structure — unchanged.** Grid of 25 native names, 2 per row, `✓ ` prefix on the current one,
note above, `Назад` below. Justification for keeping 2 columns: no documented button-text limit,
but `Bahasa Indonesia` and `Bahasa Melayu` would truncate at 3 columns on a phone.

**Two changes:**

1. **Confirm the change with a toast.** After a successful pick, call
   `query.answer(_t(chat.id, "settings_lang_changed", current=LANG_NAMES[code]))` instead of the
   silent `query.answer()`. The screen re-render is easy to miss, and Claude's own wording is
   "The interface will update automatically" — a toast makes the change legible.
   New key, must fit **200 characters** in all 25 languages (`answerCallbackQuery` limit, S5):

   | Key | RU | EN |
   |---|---|---|
   | `settings_lang_changed` | `Язык: {current}` | `Language: {current}` |

   Add it to the `test_settings_alerts_fit_telegram_limit` loop
   (`tests/test_bot_commands.py:4267-4273`).

2. **No re-ordering of the grid.** `SUPPORTED_LANGS` is sorted by code and asserted sorted at
   `tests/test_bot_commands.py:3746`; the alphabetical order is a deliberate, tested invariant.

### 4.5 First-run language flow

**Recommendation: confirm the recommendation in the task, with one refinement.**

- `/lang` is removed; language lives only in `/settings`. **Confirmed.**
- `/start` shows the language picker when no language is stored yet. **Confirmed, with a
  precondition.**
- **Refinement:** pre-mark the language implied by Telegram's `from_user.language_code` with `✓`
  instead of silently storing it.

**Why the precondition.** `lang` is only written when a user explicitly picks one
(`lumen/commands.py:2456`). So "no `lang` key" means "never chose". But it also matches every chat
created *before* the feature — showing the picker to all of them on the next `/start` would be a
one-time, untargeted prompt to the entire existing user base.

**Predicate to implement:**

```
show_picker = ("lang" not in state) and not state.get("history")
```

- New chat, never chose → picker shown. ✅
- Existing chat with history, never chose → **no** prompt; the user keeps the current behaviour and
  can open `/settings → Язык` himself. ✅
- Chat that already chose → never prompted again. ✅

Read the state without creating it: use `lumen_chat_state.chat_state.get(chat_id)` the same way
`_peek_chat_lang` does (`lumen/chat_state.py:2510-2520`), so a rejected or banned message cannot
create a state entry.

**Pre-marking, not auto-seeding.** Reuse the exact base-subtag logic from
`lumen/message_core.py:126-139` `_media_prompt_lang`:

```
code = message.from_user.language_code
base = code.strip().lower().replace("_", "-").split("-")[0]
prefill = base if base in LANG_NAMES else None
```

Do **not** use `normalize_lang` — it returns `en` for an unsupported `sv-SE`, which would
impose English on a Swedish user. This is the same reasoning already documented in that function.

The picker opens with `✓` on `prefill` (or on nothing, if unsupported). The user still has to tap.
**No state is written until he taps.** This is the safe path: no silent language change for anyone.

**What happens after selection at first run.** Store `lang`, re-render the picker in the new
language with the `✓` moved and the toast shown, and add a `Назад` button wired to
`settings:open`. The user lands back on the root panel in his language. He never has to retype
`/start`.

**What happens for existing chats that already have a language.** Nothing. `lang` is present, the
predicate is false, `/start` renders exactly as today.

### 4.6 Callback data scheme

All values are ASCII, all well under the 64-byte limit (S5).

| `callback_data` | Bytes | Branch | Rate limit | Privilege |
|---|---|---|---|---|
| `settings:open` | 13 | view | view 15/30 s | none |
| `settings:lang` | 13 | view | view | none |
| `settings:mem` | 12 | view | view | none |
| `settings:privacy` | 16 | view | view | none |
| `settings:mem:reset` | 18 | view (confirm screen) | view | **required** |
| `settings:close` | 14 | view (new) | view | none |
| `settings:lang:<code>` | 16-18 | mutation | mutation 5/30 s | **required** |
| `settings:mem:pause` | 18 | mutation | mutation | **required** |
| `settings:mem:resume` | 19 | mutation | mutation | **required** |
| `settings:mem:reset:yes` | 22 | mutation | mutation | **required** |
| `settings:data:on` | 16 | mutation | mutation | **required** |
| `settings:data:off` | 17 | mutation | mutation | **required** |

Longest is `settings:lang:fil` at 18 bytes. **No change to the existing scheme** except adding
`settings:close`.

**Unknown-callback safety.** `handle_settings_callback` already answers unknown `settings:*` data
and returns (`lumen/commands.py:2491-2494`), covered by
`test_settings_callback_answers_unknown_settings_callbacks`. `settings:close` must not fall into
that branch.

### 4.7 Migration and state

**None required.** Specifically:

- **Stored language** — unchanged. `state["lang"]` keeps its meaning and its values. No backfill,
  no migration, no version bump.
- **Stored memory flag** — unchanged. `memory_enabled` / `memory_epoch` / `memory_summary` are not
  touched by this redesign.
- **Consent** — unchanged; lives outside chat state.
- **New keys** — `settings_subtitle`, `settings_close`, `settings_closed`,
  `settings_row_privacy_on`, `settings_row_privacy_off`, `settings_lang_changed`. Six new keys ×
  25 languages = 150 strings, plus the `settings_lang_changed` placeholder `{current}` that must
  appear in the EN string and all 25 packs.
- **Removed keys** — `lang_moved` (25 strings, see §5).
- **No schema change, no state file migration, no backup-format change.**

**Safe path:** ship the string additions and the `/lang` removal in one change; the new keys are
inert until the code that reads them lands, so a partial deploy cannot produce a raw key in the
chat (`t()` falls back to the key name — which would be visible, so do not split the deploy).

---

## 5. Closed `/lang` removal checklist

Every reference, against `origin/main` (`a7c73ca`). **Nothing else in the repo references
`/lang`** — verified with `git grep -n "lang_moved\|cmd_lang\|/lang\|\"lang:\"\|'lang:'"` over
`*.py *.md *.json *.yml *.yaml`.

### 5.1 Production code — 4 sites

| # | File:line | What | Action |
|---|---|---|---|
| 1 | `bot.py:1193` | `dp.message.register(lumen_commands.cmd_lang_moved, Command("lang"))` | **Delete the line** |
| 2 | `bot.py:1194` | `dp.callback_query.register(lumen_commands.handle_lang_moved_callback, F.data.startswith("lang:"))` | **Delete, or keep as a stub — see D2** |
| 3 | `lumen/commands.py:2501-2519` | `async def cmd_lang_moved` | **Delete the function** |
| 4 | `lumen/commands.py:2522-2545` | `async def handle_lang_moved_callback` | **Delete, or keep as a stub — see D2** |

`/lang` is **not** in `setMyCommands` (`bot.py:1531-1546`) and **not** in `start_text`
(`tests/test_bot_commands.py:1224` asserts `"/lang" not in text`), so no menu or help-text edit is
needed.

### 5.2 Strings — 25 sites

Key `lang_moved`, one entry per language:

| Where | Lines |
|---|---|
| `STRINGS` (6 langs: `be en es kk ru uk`) | `lumen/lang.py:1103` (the dict literal, delete the whole block) |
| `LANG_PACKS` (19 langs) | `lumen/lang.py:1153, 1282, 1411, 1540, 1669, 1798, 1927, 2056, 2185, 2314, 2443, 2572, 2701, 2830, 2959, 3090, 3219, 3348, 3477` |

Deleting a key from `STRINGS` is safe for the parity test — it iterates `STRINGS.items()`
(`tests/test_bot_commands.py:3759`) and only asserts that *present* keys are complete.

### 5.3 Tests — 6 sites

| # | File:line | Test / assertion | Action |
|---|---|---|---|
| 1 | `tests/test_routing_golden.py:17` | `("msg", "cmd_lang_moved")` in `GOLDEN` | **Remove the entry** — the golden is an exact-order contract, so a removal must be an explicit edit here |
| 2 | `tests/test_routing_golden.py:28` | `("cb", "handle_lang_moved_callback")` in `GOLDEN` | **Remove, or replace with the stub name if D2 keeps a stub** |
| 3 | `tests/test_bot_commands.py:4282-4299` | `test_lang_redirect_points_to_settings` | **Delete the test** |
| 4 | `tests/test_bot_commands.py:4300-4380` | the `handle_lang_moved_callback` tests | **Delete, or rewrite against the stub** |
| 5 | `tests/test_bot_commands.py:3677-3703` | `test_callback_handlers_have_data_prefix_filters` — asserts `handle_lang_moved_callback` exists, has a filter, and that `lang:ru` matches it while `settings:lang` does not (lines 3683, 3685, 3697-3700) | **Rewrite**: drop the `handle_lang_moved_callback` assertions, keep the `pick` / `settings` / `draw:more` ones, and keep the `draw:moreX` negative case |
| 6 | `tests/test_bot_commands.py:5197-5200` | banned-user case list contains `(lumen_commands.cmd_lang_moved, "/lang")` | **Remove that tuple** |
| 7 | `tests/test_bot_commands.py:4382-4384` | `test_lang_menu_handlers_are_gone` — asserts `cmd_lang` and `handle_lang_callback` do not exist | **Keep as is** — it is already the right guard |

**Keep unchanged:** `tests/test_bot_commands.py:1224` (`assert "/lang" not in text`).

### 5.4 Docs — 0 sites

`git grep` over `docs/` and `README.md` finds no `/lang` or `lang_moved` reference. The only hits
are `docs/ARCHITECTURE.md:48` and `:52`, which mention `lumen/lang.py` the **module**, not the
command.

### 5.5 Post-removal verification

- `pyflakes bot.py lumen/*.py tests/*.py` — catches a dangling import or an unused name.
- `pytest -q` — `test_registration_order_matches_golden` will fail until the golden is edited.
- `pytest tests/test_bot_commands.py -v` and `pytest tests/test_routing_golden.py -v`.
- Manual: `/lang` in a private chat must produce **no bot response at all** (the command falls
  through to `handle_message` and is treated as text — verify this is acceptable, see D1).

---

## 6. Prioritized audit findings

Severity: **H** = must fix before the redesign ships, **M** = fix in the same release,
**L** = nice to have.

| # | Sev | Finding | Evidence | Proposed fix |
|---|---|---|---|---|
| A1 | **H** | The panel is sent as a **reply**, so Telegram draws a reply header (the quoted `/settings`) above the panel text — the "stray label". Every AI answer in a DM already avoids this via `_answer_sender`. | `lumen/commands.py:2394` (`cmd_settings`), `:2518` (`cmd_lang_moved`), `:82` (`cmd_start`), `:2193`/`:2236` (`cmd_reset`) vs `lumen/rich.py:100-111` | Route these through `lumen_rich._answer_sender`: `bot.send_message` in private chats, `message.reply` only in groups |
| A2 | **H** | **First-run language is English for everyone.** `_chat_lang` falls back to `DEFAULT_LANG`; nothing seeds `lang` from `from_user.language_code`, even though the codebase already has that logic for media prompts. | `lumen/chat_state.py:2495-2501`; contrast `lumen/message_core.py:126-139` | Implement §4.5: picker on `/start` when `lang` absent **and** history empty, pre-marking the client language |
| A3 | **H** | `/lang` still exists as a live handler. The owner asked for complete removal. | `bot.py:1193-1194`; `lumen/commands.py:2501-2545` | Execute §5 |
| A4 | **M** | **Privacy is the only row without a current value**, while Language and Memory both show theirs. This is the visible inconsistency in the owner's screenshot and the one place the panel breaks Claude's row pattern. | `lumen/commands.py:2255-2267`; `settings_row_privacy` at `lumen/lang.py:975` is a bare `Приватность` / `Privacy` | Add `settings_row_privacy_on` / `_off`; keep `settings_row_privacy` as the screen title |
| A5 | **M** | **No way to dismiss the panel.** It stays in the chat forever, and in a group it is permanent clutter. | `_settings_view` builds exactly 3 rows, `lumen/commands.py:2254-2268` | Add `Закрыть` / `Close` → `settings:close` (§4.2) |
| A6 | **M** | **No confirmation when the language changes.** The screen re-renders in the new language, which is easy to miss, and the user cannot tell whether the tap registered. | `lumen/commands.py:2444-2458` — `query.answer()` with no text | Toast via `query.answer(text)` with `settings_lang_changed`, ≤200 chars in all 25 packs |
| A7 | **M** | **The 48-hour edit guard is applied to every message, but the Bot API scopes that rule to business messages the bot did not send and that carry no inline keyboard.** A settings panel is bot-sent *with* an inline keyboard, so it should stay editable; after 48 h the code re-sends a **second** panel instead of editing. | `lumen/commands.py:2355-2362` vs S5: *"business messages that were not sent by the bot and do not contain an inline keyboard can only be edited within 48 hours from the time they were sent"* | **Verify with one live probe** (owner-only), then narrow the guard to the documented case. Do not change on the doc alone — the conservative behaviour may be deliberate |
| A8 | **M** | **Group users are never told about the wake word.** `/start` in a group appends only `group_history_notice`; nothing mentions that the bot answers to `люмен` / `lumen`. | `bot.py:211-212` (`GROUP_WAKE_WORDS` default `люмен,lumen`); `lumen/commands.py:76-79`; `grep "wake\|Люмен" lumen/lang.py` → **0 matches** | Add a group-only hint line to `cmd_start` (new key, 25 langs). Keep it out of private chats |
| A9 | **M** | **Language screen is 13 rows tall** (25 languages, 2 per row). Usable but the panel message becomes very long on a phone. | `lumen/commands.py:2275-2284` | Keep 2 columns (3 would truncate `Bahasa Indonesia` / `Bahasa Melayu`). If the owner wants it shorter, the only clean option is a 3-column grid with an explicit truncation-accepted decision — **do not** paginate or hide languages |
| A10 | **L** | **Screen title reuses a row key.** The privacy screen title is `settings_row_privacy`, while the memory screen has its own `settings_memory_title`. Inconsistent key usage. | `lumen/commands.py:2327` vs `:2295` | Once A4 adds `settings_row_privacy_on`/`_off`, introduce `settings_privacy_title` for symmetry |
| A11 | **L** | `/help` works (aliased to `/start`) but is absent from the `/` menu; `/stop` likewise. A user who types `/help` out of habit gets the start screen, which is correct, but neither is discoverable. | `bot.py:1186`, `bot.py:1191`; menu at `bot.py:1531-1535` | Leave out of the menu — the menu is a curated five. Optionally mention `/stop` in `start_text` |
| A12 | **L** | **Viewing `/settings` in a group is not privilege-gated**; only mutations are. Any member can open the panel and read the state. | `lumen/commands.py:2382-2394` (no `_is_privileged_in_chat`) vs `:2425`, `:2451`, `:2463`, `:2472`, `:2484` | Intended: it is a read-only menu. **No change** — recorded so it is not mistaken for a bug |
| A13 | **L** | Rate limits are asymmetric and undocumented in the UI: navigation 15/30 s, mutations 5/30 s. A user hammering Back hits `rate_limited` with no explanation of which limit. | `lumen/limits.py:48`, `:100-107`; `lumen/commands.py:2421-2423` | Acceptable. If it ever becomes a complaint, raise `SETTINGS_VIEW_MAX_REQUESTS` rather than adding copy |
| A14 | **L** | `settings_lang_note` says `Меняет сообщения бота. Ответы всегда на языке вопроса.` — this is already the same reassurance Anthropic ships (S2). | `lumen/lang.py:991` | **No change** — do not "improve" it |

### 6.1 Explicitly checked and found clean

- **No provider or model name leaks to non-owner users.** `AGENTS.md` invariant holds; owner-only
  keys are allow-listed at `tests/test_bot_commands.py` (`_OWNER_ONLY_KEYS`).
- **Callback prefixes cannot collide.** `settings:`, `lang:`, `pick:`, `stop:`, `draw:more` are
  disjoint, and `test_callback_handlers_have_data_prefix_filters` asserts each filter's positive
  and negative cases.
- **Unknown `settings:*` callbacks are answered**, so the progress bar always stops.
- **No dead end inside the settings tree** — every sub-screen has a Back, and the reset confirm's
  Back correctly returns to Memory, not to the root.
- **The status/streaming layer is already Claude-shaped** (`✻ Думал N с`, `✓ <stage>`, `· <host>`,
  expandable blockquote) — `lumen/status.py:250-300`. Nothing to redesign there.
- **Placeholder integrity is machine-enforced** in all 25 packs.

---

## 7. Open decisions that need the owner's word

Each has a recommended default and its effect. Everything else in this document is decided.

### D1 — What happens when someone types `/lang` after removal?

Once `Command("lang")` is unregistered, `/lang` falls through to the catch-all `handle_message` and
is sent to the model as ordinary text. The model will answer something invented about a command
that no longer exists.

- **Recommended default:** register nothing; accept the fall-through. Telegram itself shows `/lang`
  as an unknown command once it leaves `setMyCommands`, and the bot's own `/` menu never listed it.
- **Effect:** zero code, but a user who types `/lang` gets an AI answer instead of a redirect.
- **Alternative:** keep a one-line handler that replies `Язык теперь в /settings.` with a
  `settings:lang` button. That contradicts "delete completely" and needs a 25-language string.
- **Owner must choose.**

> **Correction (2026-12-09, adversarial review).** The justification above is wrong on one point.
> Telegram does not mark `/lang` as an unknown command after it leaves `setMyCommands`: the command
> menu is a hint list only, and any text that looks like a command still reaches the bot as a plain
> message. The real consequence of the fall-through is therefore not a confusing label but a paid
> model turn, a limit charge and a history entry for a command the owner asked to remove.
> **Resolved as:** the typed `/lang` is dropped before any turn is built (`_is_removed_lang_command`
> is the first line of `_handle_message`), so the bot stays silent. See PR #82.

### D2 — What happens to old messages that still carry `lang:<code>` buttons?

`handle_lang_moved_callback` exists precisely because old panels with `lang:` buttons are still in
users' chats. If it is deleted, those buttons match no handler, so `answerCallbackQuery` is never
called and Telegram shows a progress bar that never resolves (S5: clients display it until the bot
answers). The button stays tappable forever.

- **Recommended default:** delete the `/lang` **command** handler (that is what the owner asked
  for) but keep a minimal `lang:` **callback** stub that answers the query and opens the language
  screen — i.e. keep `lumen/commands.py:2522-2545` and `bot.py:1194`, delete only
  `lumen/commands.py:2501-2519` and `bot.py:1193`.
- **Effect:** `/lang` dies immediately; old buttons still work. Cost: one small function and one
  registration line survive, and `tests/test_routing_golden.py:28` stays.
- **Alternative:** delete both. Cleaner tree, but every existing `lang:` button in every user's
  chat becomes a dead control that spins.
- **Owner must choose.** If he says "delete everything", D2 resolves to full deletion and the
  dead-button behaviour is accepted knowingly.

### D3 — Which base branch does the implementation use?

Local `main` (`bf5a5d9`) is 64 commits behind `origin/main` (`a7c73ca`) and predates the merged
Claude-style settings work. `AGENTS.md` forbids the agent from moving the checkout.

- **Recommended default:** the owner provides an isolated worktree or `agent/<topic>` branch
  **based on `origin/main`**.
- **Effect:** implementing on local `main` would redo work that already exists and would conflict
  with 64 commits of unrelated changes.
- **Owner must act** — this is a blocker, not a preference.

### D4 — Should the language grid stay 2 columns?

- **Recommended default:** keep 2 columns (13 rows).
- **Effect:** no truncated labels; the panel message is tall.
- **Alternative:** 3 columns (9 rows) with `Bahasa Indonesia` / `Bahasa Melayu` truncating on
  phones.
- **Owner must choose only if he dislikes the tall panel.** Low stakes.

### D5 — Is A7 (the 48-hour edit guard) a bug or a deliberate conservative choice?

The Bot API scopes the 48-hour edit restriction to business messages the bot did not send and that
have no inline keyboard. The code applies it to every message. I could not verify the live
behaviour — driving the live bot is forbidden.

- **Recommended default:** the owner runs **one** manual check — open `/settings`, wait or use an
  old panel, tap a button after 48 h — and reports whether Telegram edited or refused.
- **Effect:** if Telegram edits, the guard can be narrowed and the duplicate-panel behaviour
  disappears. If it refuses, the guard is correct and only its comment should be updated to cite
  the real scope.
- **Owner must run it.** Do not change the guard on documentation alone.

---

## 8. Suggested phasing

**Phase 1 — `/lang` removal + the two must-fix findings.** (A3, A1, A2)
Scope: §5 checklist; `cmd_settings` / `cmd_start` / `cmd_reset` sender fix; first-run language
picker (§4.5).
Dependencies: D1, D2, D3.
Observable acceptance:
- `/lang` produces no redirect message.
- `/settings` in a private chat renders with **no reply header** above the text.
- A brand-new chat (no `lang`, no history) gets the language picker on `/start`, with `✓` on the
  Telegram client language when supported.
- A chat with history and no `lang` gets **no** picker.
- A chat with a stored `lang` gets **no** picker.
- `pytest -q` green; `test_registration_order_matches_golden` updated deliberately.

**Phase 2 — panel polish.** (A4, A5, A6)
Scope: privacy row value, `Закрыть`, language-change toast; new keys × 25 languages.
Dependencies: Phase 1.
Observable acceptance:
- All three root rows show a current value.
- `Закрыть` removes the panel; in a group without delete rights it degrades to a "closed" text.
- Picking a language shows a toast ≤200 chars in the chosen language.
- `test_lang_table_covers_all_keys_in_all_languages` and
  `test_settings_alerts_fit_telegram_limit` green.

**Phase 3 — audit tail.** (A7, A8, A10, A11)
Scope: 48-hour guard (after D5), group wake-word hint, privacy title key.
Dependencies: D5 for A7.
Observable acceptance:
- A group `/start` mentions how to address the bot.
- After D5, a panel older than 48 h either edits in place (guard narrowed) or the guard's comment
  cites the real API scope.

---

## 9. Verification performed for this document

| Check | How | Result |
|---|---|---|
| Local `main` vs `origin/main` | `git merge-base --is-ancestor`, `git rev-list --left-right --count` | local is an ancestor; `origin/main` 64 ahead |
| `732d62c` merged? | `git merge-base --is-ancestor 732d62c origin/main` | **YES, merged** |
| `732d62c` in local HEAD? | `git merge-base --is-ancestor 732d62c HEAD` | **NO** |
| Code read | `git archive origin/main` → temp dir; all line numbers from that tree | 1878-line `bot.py`, 3234-line `commands.py`, 4116-line `lang.py` |
| `/lang` reference sweep | `git grep` over `*.py *.md *.json *.yml *.yaml` | 4 production sites, 25 strings, 6 test sites, **0 doc sites** |
| String extraction | Imported `lumen.lang` from the temp tree, dumped RU/EN for every `settings_*` and `lang_moved` key | 26 keys dumped |
| Claude sources | 4 pages fetched and read in full | S1-S4, all reachable |
| Telegram limits | `core.telegram.org/bots/api` fetched; limits grepped from the saved source | `callback_data` 1-64 B; text 1-4096; `answerCallbackQuery.text` 0-200; edit note; answer-always note |
| aiogram `reply` vs `answer` | Context7 `/aiogram/aiogram` — `Message.answer` source shows `reply_parameters=None` | Confirmed |
| Code modified | — | **None.** No commit, no branch, no checkout switch |

**Not verified (stated as such above):** the live behaviour of the 48-hour edit rule (D5); the
exact in-app rendering of Claude's language picker and Privacy section; that the stray label in the
owner's screenshot is the reply header and not a second cause.

---

## 10. How the open decisions landed

Shipped on `agent/settings-ui-redesign`, merged to `main` as PR #82 (`8269b53`) on 2026-12-09.
Three adversarial reviews ran after this document; the fixes below reflect their findings.

| Decision | Outcome |
|---|---|
| D1 — typed `/lang` | Recommendation **overridden**. The fall-through was not harmless: it cost a paid model turn, a limit charge and a history entry. `_is_removed_lang_command` is now the first line of `_handle_message`, so the command is dropped silently before any turn is built. |
| D2 — old `lang:<code>` buttons | Shim kept. `handle_lang_moved_callback` stays registered and opens the language screen, so `answerCallbackQuery` always fires and no button spins forever. |
| D3 — base branch | Implementation branched from `origin/main` (`a7c73ca`) in an isolated worktree. The shared checkout was 64+ commits behind and was not moved. |
| D4 — language grid | Kept 2 columns, native language names, `✓ ` prefix on the current one. |
| D5 — 48-hour edit guard | Kept unchanged, including its pre-existing generic 48-hour docstring; the scoped Bot API rule from A7/D5 is not cited there. Past 48 h the stale panel delete is attempted before a fresh one is sent; if the delete is refused (e.g. a group without delete rights) the fresh panel is sent anyway and the stale one may remain. Live behaviour of the delete-then-resend path is still owner-only. |

Findings A1-A6 and A8, A10 shipped as specified. A7 kept its conservative guard, because the live
probe that would justify narrowing it is owner-only; the stale panel delete is now attempted
before a fresh one is sent, so when the delete succeeds a refused edit no longer leaves two panels
behind — when it is refused, the fresh panel is sent anyway and the stale one may remain.
A11-A14 landed as recorded: no
change.

Additional defects found in review and not in the original spec:
English-tap dead end in the first-run picker, missing intro after the pick, wake-hint contradicting
the `GROUP_WAKE_WORDS` env, group intro leak, HTML injection through the wake word, callback answer
ordering, client-language frame for non-English users, and the paid-turn cost of a typed `/lang`.

**Still unverified:** every point in §9 marked as such, plus live bot behaviour end to end. See the
smoke checklist in [docs/OPERATIONS.md](../OPERATIONS.md).
