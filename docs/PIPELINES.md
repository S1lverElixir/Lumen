# Feature pipelines

How images, TikTok media, speech and captionless attachments are produced. Routing between chat models is covered in [ROUTING_AND_SEARCH.md](ROUTING_AND_SEARCH.md).

## Image generation

`/draw` falls back across providers, not models: Cloudflare Workers AI (`@cf/black-forest-labs/flux-2-klein-4b`, `CLOUDFLARE_IMAGE_MODEL`) is primary and does both generation and reference edits; Pollinations.ai (`sana`) is the reserve and only generates. `CLOUDFLARE_EDIT_MODEL` defaults to the same model.

- The provider is paused, not the route, on `402 FREE_LIMIT`, network failures and 5xx answers through the relay. A content-moderation refusal is terminal for that request and costs the personal slot as well: the model computed the picture before the filter rejected it, so a loop of forbidden descriptions must not burn the shared budget.
- Every request carries a random `seed`; without one a repeated prompt returns the byte-identical picture. `sana` adds `safe=true` and refuses prompts that are still non-ASCII, because Cyrillic is mangled while the URL is parsed.
- A picture Telegram rejects as a photo (over 10 MB) is delivered as a document instead of being lost after the generation was charged. `IMAGE_MAX_BYTES` caps provider responses.
- `IMAGE_GLOBAL_CONCURRENCY` generations may run per process and one per user at a time. `IMAGE_DAILY_NEURONS` stops drawing before any provider is called; `IMAGE_DAILY_LIMIT` is the picture count in the refusal text and `/stats`. The chain stays inside `DRAW_TOTAL_BUDGET_SEC`.

### Prompt preparation

Before the first provider call, one Munito request rewrites a generation request into a finished picture description (30–60 English words, craft detail only) and an edit request into a translated instruction, because an edit prompt that recounts the whole scene loses what has to change. Literal text to be rendered stays quoted and verbatim; counts and colors are kept; the result is clipped at `IMAGE_PROMPT_MAX_CHARS` on a word boundary. A series prepares the description once. Any failure, empty answer or missing budget sends the original wording, so the picture still arrives. Rewrite and context calls run with `service=True` (not counted as model failures) and carry their own daily cap, `IMAGE_DESC_DAILY_LIMIT`; when it is spent the picture is drawn from the user's wording.

A meta-refusal («I can't generate that») or an identity leak in the rewrite is rejected by `_DRAW_REFUSAL_RE` and the leak detector, and the user's own wording is sent. The resolver payload puts the current request first and trims history to what fits; history lines enter through `_flatten_untrusted` as data. The number of variants is read from the human's phrase, never from the resolver's answer. Frame words are matched with word boundaries and explicit phrases, so "imposter" and "a cat telling stories" keep the square default while "instagram stories" and «обои на телефон» get theirs.

### Triggers

Trigger matching lives in `lumen/message_parse.py`, dispatch in `lumen/message_core.py`; the accepted and rejected phrasing matrix is `tests/test_draw_triggers.py`.

- An explicit draw verb starts a generation. Fillers («ну нарисуй», «мне, пожалуйста»), an imperative in the middle, an artifact noun with a request verb («хочу картинку с котом», «make me an image of a cat») and polite forms all count.
- A question or a service verb («как нарисовать кота», «покажи картинку», «how do I draw a cat») does not. «сделай картинку кота» is a generation while «сделай эту картинку ярче» is an edit — the demonstrative wins over the weak verb.
- An edit needs a real reference: the attachment, a replied photo, up to two at once for «совмести это с этим», and for strong verbs the requester's own recent photo. Weak verbs («добавь звезду», «убери текст») apply only to the picture the bot generated itself inside `DRAW_EDIT_CONTEXT_TTL_SEC`.
- A request that names no artifact word («хочу увидеть кота на луне») is resolved by one short question over this chat's history (`DRAW_CONTEXT_TIMEOUT_SEC`); the answer is either a finished description or `NONE`, which leaves the message on the text route. With an attached or replied photo, «это» edits that photo.
- A number next to the word for a variant is checked before the edit branch. «ещё вариант X» naming a new subject draws that subject; «ещё вариант» alone repeats the stored description only while the bot's own generation is inside `DRAW_EDIT_CONTEXT_TTL_SEC`.

### Aspect ratio

Aspect ratio comes from the user's own words, never from the rewritten description: explicit markers (16:9, 9:16, 4:3, 3:4, 3:2, 2:3, 4:5, 5:4, 1:1, 21:9 in Cyrillic and Latin `x`, «вертикальная», «панорамная», «widescreen») win. Otherwise the artifact picks a ChatGPT-like default: poster or book cover → 2:3, phone wallpaper or story → 9:16, banner or preview → 16:9, logo or avatar → 1:1. Single adjectives are excluded, and digit boundaries are required so "13:45" is not read as 3:4. An edit reuses the orientation of its first reference.

### Versions

Every generation appends `{file_id, mime, prompt, user, ts, as_document}` to `draw_versions` (capped at five) and clears `draw_redo`, because a redo after a new drawing would return a picture from another branch. «верни предыдущий вариант» moves the last version to `draw_redo` and re-sends the new last one by `file_id` — no provider call and no personal slot; «верни обратно» walks back. The re-send carries the «Ещё вариант» keyboard, strips it from the previous anchor, refreshes `last_draw_prompt`/`last_drawn_at`, and enters media history like any generation. Someone else's picture in a group is refused with the same rule as the pick button; an empty history answers `draw_no_versions`; `/reset` forgets both lists and removes the keyboard. Both lists are part of the chat snapshot.

## TikTok

Downloads go through the public TikWM API (`tikwm.com`); no account or API key is needed. The bot never re-encodes video or photos; bytes reach Telegram as TikWM served them. MP3 tags are the exception and are rewritten with mutagen.

- **Quality.** Video is requested with `&hd=1`; among the variants (`hdplay`/`play`/`wmplay`, each with a known size) the best one that fits Telegram's upload limit is picked, and if Telegram still rejects it the next lighter variant is tried. A download failure keeps its reason: an oversized file answers "too big", a network or blocked download answers "could not fetch", and only a genuinely empty answer says the content may be deleted. An already canonical `…/@user/video|photo/<id>` link goes straight to TikWM; every other TikTok link, including `vm.`, `vt.` and `www.tiktok.com/t/…` short links, is resolved through TikTok.com.
- **Slideshows.** TikTok allows up to 35 slides; Telegram accepts 10 per media group. The post is downloaded in parallel under one process-wide media slot and sent as several groups, never with a trailing group of exactly one item. A slide above Telegram's per-file cap is skipped before ffprobe/ffmpeg runs. A squeezed reservation is retried once with the larger remaining budget; when the declared size already exceeds the video ceiling the retry is skipped, and an unknown size keeps that single retry (a 45 MB file can still hide under the 50 MB cap).
- **Live slides.** TikWM exposes a separate `live_images` field; each downloaded slide is also checked by magic bytes (`ftyp` for MP4, EBML for WebM) rather than trusting the field alone.
- **Music.** For licensed tracks TikWM exposes only "original sound" and the author's avatar. The bot reads TikTok's DSP song id (`tt2dsp.SongId`) from the video page and resolves title, artist and artwork through the free iTunes Lookup API; artwork is downscaled to 320×320 with ffmpeg. If the page is unreachable, the TikWM label is kept rather than inventing a title from the handle. The tagged MP3 is uploaded from the temporary file, so only one full track buffer is retained.
- **Delivery outcome.** A media upload whose result is unknown is never re-sent and never reported as delivered: the person is told to check the chat before retrying. Upload timeouts scale with the payload and are clipped to the remaining message budget.
- TikWM rejects Hugging Face egress with an empty `403`; the proxy (`TIKWM_API_BASE_URL`) is the only fix that works, and throttling, retries and spoofed headers stay as defense in depth. TikTok deliveries are excluded from the daily answer quota; media downloads share `MEDIA_GLOBAL_CONCURRENCY` (default 2).

## Text-to-speech

TTS uses the Gemini TTS models in `GEMINI_TTS_MODELS` only. A call counts as success only once audio bytes exist: a `200` with an empty or padding-only payload is an error, because it would otherwise produce a valid 44-byte RIFF and deliver a silent voice note while clearing a previous `429` cooldown.

The container is sniffed from bytes, not from the promised mime: the MPEG frame header is read with the real version and layer bit positions, an `ID3` prefix counts as a tag rather than proof of a playable MP3, and ADTS (`FFF1`/`FFF9` with a profile other than the reserved `11`) is recognized as AAC. When ffmpeg produced no output for something merely guessed to be MP3, the call fails instead of sending a silent or undecodable note. Known limit: a PCM stream that ffmpeg wraps into a noisy-but-valid OGG still ships.

A rate limit anywhere in the exception chain keeps its verdict, so an exhausted model gets the 10-minute cooldown (`QUOTA_RATE_LIMIT_COOLDOWN_SEC`). `/tts` falls back on cancellation during synthesis, on the status bubble, on status deletion and in the send loop; one `ERROR` record per model per call is kept, and the logging path itself never raises. Daily voice limits follow the per-feature quota family.

## Voice and audio input

Voice notes and audio attachments are transcribed by Groq Whisper first, because it is far cheaper than spending Gemini quota on audio; the text then enters the normal text route. If transcription fails, is unavailable, or the file is over `VOICE_TRANSCRIBE_MAX_BYTES` (10 MB), the audio goes to Gemini audio input instead.

## Captionless media

A photo, video or voice note sent without text receives a description or summary in the chat's language. New chats with no language chosen in `/settings` fall back to Telegram's client language; unsupported codes fall back to the model's own choice. A captionless photo sent after a pending request ("I'll send a photo, which one suits me?") answers that request instead of describing the photo.
