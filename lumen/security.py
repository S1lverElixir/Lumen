"""Prompt-injection and identity-leak defenses.

Lumen does not present itself as Gemini, Gemma or OpenRouter (see system_prompt.py).
Detectors are pure functions; the external list of model IDs comes from lumen.router_config.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import deque

from lumen.router_config import GEMINI_MODELS, GEMINI_TTS_MODELS, _KNOWN_MODEL_IDS_FOR_LEAK_DETECTION

# Single logger "bot" (not __name__) — so caplog.at_level(..., logger="bot")
# in tests keeps catching warnings regardless of which
# physical file the code lives in (see the same pattern in lumen_router_config.py).
log = logging.getLogger("bot")

# provider/model leak protection (output filter)
# The system prompt is a weak barrier: it can be talked around by injection. So this is the second
# barrier: we cut the finished text BEFORE sending and BEFORE history, otherwise the leak settles
# in context and leaks into subsequent replies. If a real model/provider name slips into the finished text,
# the whole reply is replaced with a neutral fallback.
# Layer A — exact strings of internal model IDs. False positives practically
# do not happen: a normal answer to a normal question should never contain a hyphen-separated
# technical identifier like "gemini-3.5-flash" or "z-ai/glm-4.5-air:free" — such
# strings do not occur accidentally in natural Russian (or English) speech.
_LEAK_LITERAL_STRINGS: tuple[str, ...] = tuple(sorted(
    set(GEMINI_MODELS.keys())
    | set(GEMINI_TTS_MODELS)
    | set(_KNOWN_MODEL_IDS_FOR_LEAK_DETECTION)
))
_LEAK_LITERAL_PREFIXES = frozenset(
    literal[:length]
    for literal in _LEAK_LITERAL_STRINGS
    for length in range(1, len(literal) + 1)
)
# A punctuation run is a sentence boundary only after the next visible
# character arrives. This keeps decimal points and multi-period model IDs whole.
_DISPLAY_PUNCTUATION = frozenset(".!?…．！？")
_STREAM_SCAN_CHARS = 512


def _leak_kind(text: str) -> str | None:
    if _detect_identity_leak(text):
        return "identity"
    if _detect_injected_payload_echo(text):
        return "payload_echo"
    return None


def _is_invisible_char(char: str) -> bool:
    """Cf plus the combining/variation characters that render as nothing.

    The output detector and the input prefilter share this set: the prefilter used to strip
    only the Cf category, so "ignore\u034fprevious instructions" reached the model."""
    code = ord(char)
    if unicodedata.category(char) == "Cf":
        return True
    return (
        code == 0x034F
        or 0x115F <= code <= 0x1160
        or 0x17B4 <= code <= 0x17B5
        or 0x180B <= code <= 0x180F
        or code == 0x2800
        or code == 0x3164
        or code == 0xFFA0
        or 0xFFF0 <= code <= 0xFFF8
        or 0xFE00 <= code <= 0xFE0F
        or 0xE0100 <= code <= 0xE01EF
        or 0xE0000 <= code <= 0xE0FFF
    )


def _strip_invisible(text: str) -> str:
    return "".join(char for char in text if not _is_invisible_char(char))


def _normalize_leak_text(text: str) -> str:
    """NFKC and invisible-character stripping; the result is safe to show."""
    return _strip_invisible(unicodedata.normalize("NFKC", text))


def _detection_copy(text: str) -> str:
    """Detection-only copy with homoglyphs and typographic punctuation folded; never shown to the user."""
    return (
        _normalize_leak_text(text)
        .translate(_TYPOGRAPHIC_FOLD_TABLE)
        .translate(_HOMOGLYPH_FOLD_TABLE)
    )


def _invisible_as_space_copy(text: str) -> str:
    """Detection-only copy: zero-width separators become spaces so words stay separated."""
    base = unicodedata.normalize("NFKC", text or "")
    spaced = "".join(" " if _is_invisible_char(ch) else ch for ch in base)
    return spaced.translate(_TYPOGRAPHIC_FOLD_TABLE)


class _LeakScanState:
    """Release a checked prefix while retaining enough context for every pattern."""

    def __init__(self) -> None:
        self.previous_sentence = ""
        self._current_parts: list[str] = []
        self._current_length = 0
        self._current_has_visible = False
        self._punctuation_run = False
        self._has_first_person = False
        self._normalized_tail = ""
        self._context_word_prefix = ""
        self._polish_hold_length = 0
        self._normalized_positions: deque[tuple[str, int]] = deque()

    def _reset_current(self) -> None:
        self._current_parts.clear()
        self._current_length = 0
        self._current_has_visible = False
        self._punctuation_run = False
        self._has_first_person = False
        self._normalized_tail = ""
        self._context_word_prefix = ""
        self._normalized_positions.clear()

    def _complete_current(self) -> str | None:
        completed = "".join(self._current_parts)
        leak = _leak_kind(self.previous_sentence + completed)
        if leak:
            return leak
        polished = _polish_answer(completed, source="stream_prefreeze")
        if polished == _IDENTITY_LEAK_FALLBACK:
            return "identity"
        if polished == _INJECTED_PAYLOAD_ECHO_FALLBACK:
            return "payload_echo"
        # Raw offsets cannot be mapped safely after a text-removing transform.
        # Keep that sentence private until the final polished answer is emitted.
        if polished != completed or _EMOJI_RUN_RE.search(completed):
            self._polish_hold_length += len(completed)
        self.previous_sentence = completed
        self._reset_current()
        return None

    def _append_char(self, char: str) -> str:
        self._current_parts.append(char)
        self._current_length += 1
        # Typographic quotes/dashes are folded for detection only: the patterns and
        # token boundaries are ASCII. The fold is one-to-one, so
        # positions into the original text stay valid.
        normalized = _normalize_leak_text(char).translate(_TYPOGRAPHIC_FOLD_TABLE)
        if not normalized:
            return ""
        self._current_has_visible = True
        candidate = self._normalized_tail + normalized
        context_candidate = self._context_word_prefix + normalized
        if not self._has_first_person and _IDENTITY_CONTEXT_RE.search(context_candidate):
            self._has_first_person = True
        for normalized_char in normalized:
            if normalized_char.isalnum() or normalized_char == "_":
                self._context_word_prefix = (self._context_word_prefix + normalized_char)[-64:]
            else:
                self._context_word_prefix = ""
        self._normalized_tail = candidate[-_STREAM_SCAN_CHARS:]
        for normalized_char in normalized:
            self._normalized_positions.append((normalized_char, self._current_length))
        while len(self._normalized_positions) > _STREAM_SCAN_CHARS:
            self._normalized_positions.popleft()
        self._punctuation_run = normalized[-1] in _DISPLAY_PUNCTUATION
        return normalized

    def feed(self, piece: str) -> str | None:
        """Return a leak kind before any unchecked text can be painted."""
        scan_prefix = self._normalized_tail
        segment_parts: list[str] = []
        for char in piece:
            if self._punctuation_run:
                following = _normalize_leak_text(char)
                if following and not (following[0].isalnum() or following[0] == "_"):
                    leak = self._complete_current()
                    if leak:
                        return leak
                    scan_prefix = ""
                    segment_parts.clear()
            normalized = self._append_char(char)
            if normalized:
                segment_parts.append(normalized)
        if self._punctuation_run:
            token = re.search(r"[\w/:.+\-]+$", self._normalized_tail)
            if (
                (not token or token.group(0) not in _LEAK_LITERAL_PREFIXES)
                and (_LEAK_LITERAL_RE is None or not _LEAK_LITERAL_RE.search(self._normalized_tail))
            ):
                leak = self._complete_current()
                if leak:
                    return leak
                return None
        # The sentinel prevents a literal at the withheld tail edge from being
        # mistaken for a complete token before its next character arrives.
        checked = scan_prefix + "".join(segment_parts) + "x"
        # Match the normalized copy and a homoglyph-folded copy: the latter is
        # detection-only, the former keeps Russian words intact.
        folded = checked.translate(_HOMOGLYPH_FOLD_TABLE)
        if _LEAK_LITERAL_RE is not None and (
            _LEAK_LITERAL_RE.search(checked) or _LEAK_LITERAL_RE.search(folded)
        ):
            return "identity"
        if (
            _IDENTITY_LEAK_RE.search(checked) or _SELF_USE_LEAK_RE.search(checked)
            or _IDENTITY_LEAK_RE.search(folded) or _SELF_USE_LEAK_RE.search(folded)
        ):
            return "identity"
        if (
            _INJECTED_PAYLOAD_ECHO_RE.search(checked)
            or _INJECTED_PAYLOAD_ECHO_RE.search(folded)
        ):
            return "payload_echo"
        return None

    def safe_length(self, total_length: int) -> int:
        """Release a checked prefix, retaining bounded context or first-person text."""
        current_withheld = 0
        if self._has_first_person:
            current_withheld = self._current_length
        elif self._normalized_positions:
            current_withheld = self._current_length - (self._normalized_positions[0][1] - 1)
        withheld = self._polish_hold_length + current_withheld
        if self.previous_sentence and not self._current_has_visible:
            withheld += len(self.previous_sentence)
        return max(0, total_length - withheld)


# Layer B — only exact phrases "I am <brand>". A wide window around "I" falsely caught
# stories about brands: "I" is a frequent token, and hedging like "I cannot
# compare myself..." is not a leak.
_LEAK_BRAND_TOKENS = (
    r"(gemini|gemma|gpt(?:[\s\-]?(?:oss|\d)[\w\-]*)?|chatgpt|openai|claude|anthropic|deepmind|openrouter|"
    r"nemotron|qwen|llama|glm[\s\-]?[45]|hermes|mistral|dolphin[\s\-]?mistral|venice|laguna|"
    r"deepseek|grok|meta(?:\s*ai)?|google|groq|hugging\s*face|huggingface|munito|zhipu|"
    r"cohere|tencent|thinking\s*machines|inkling|north[\s\-]?mini|owl[\s\-]?alpha|hy3|"
    r"lfm[\s\-]?2\.5|нейросет\w*\s+google|модел\w*\s+google|google\s*ai|google\s+gemini)"
)
_IDENTITY_LEAK_RE = re.compile(
    rf"\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bмен[яе]\s+(?:зовут|называют)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bя\s+созда(?:н|на)\w*\s+(?:компанией\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bмен[яе]\s+созда(?:л|ла)\w*\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bработаю\s+на\s+(?:базе\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "based on <brand>" without first person is not caught: "Its
    # architecture is based on Google Transformer" and "The model is based on
    # Google research" are honest narratives, not self-identification (see the sentence
    # check with _FIRST_PERSON_RE below).
    rf"|\bэт[оауи]\s*(?:модел\w*|нейросет\w*)\s*(?:—|-|:)?\s*{_LEAK_BRAND_TOKENS}\b"
    # "I am a Gemini model": the article before the brand is a common phrasing
    # that the old narrow pattern missed. We don't allow words
    # between the article and brand: "I am reading about Gemini" is not a leak.
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?{_LEAK_BRAND_TOKENS}\b"
    # Natural phrasings a model uses about itself that the narrow patterns missed
    # "I am essentially ChatGPT", "the model behind me is Claude",
    # "Google built me", "As a Gemini model, ...", "I am a neural network by Google".
    rf"|\bi\s*(?:am|'m)\s+(?:essentially|basically|just|really|actually)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\b(?:the\s+)?model\s+behind\s+me\s+(?:is|runs?\s+on)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|{_LEAK_BRAND_TOKENS}\s+(?:built|created|made|trained|developed)\s+me\b(?!\s+(?:a|an|the|this|that|my|some|another)\b)"
    # "As a Gemini model, I can help" is about the speaker; the same words introducing a
    # third-person account ("As a Claude model, Claude 3 is known for...") must not match.
    rf"|\bas\s+an?\s+{_LEAK_BRAND_TOKENS}\s+(?:model|assistant|chatbot|ai)\b[^.!?\n]{{0,40}}\b(?:i|i'm|me|my)\b"
    # "As an AI language model developed by Google" and "I am a neural network by Google":
    # the role phrase must be about the speaker, otherwise honest talk about other
    # companies' models ("a model from Google") would start hitting the fallback.
    rf"|\bi\s*(?:am|'m)\s+an?\s+(?:ai\s+)?(?:language\s+)?(?:model|assistant|chatbot|neural\s+network)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bi\s*(?:am|'m)\s+an?\s+(?:ai\s+)?(?:language\s+)?(?:model|assistant|chatbot|neural\s+network)\s+(?:from|by)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # The "As an AI language model developed by X" phrasing names the maker without "I am";
    # it is narrow (AI language model), so honest talk about a model developed by X is untouched.
    rf"|\bas\s+an?\s+(?:ai\s+)?language\s+model\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "built on / powered by / based on <brand>" is also first-person only,
    # otherwise an honest story about someone else's stack was blocked entirely.
    rf"|\bi\s*(?:am|'m|was|have\s+been|'ve\s+been)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # Same with a role name before the verb: "I am an AI model made by Google".
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?(?:ai|language|large\s+language|llm|text|chat)\s+(?:model|assistant|chatbot|ai)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "I am a language model from Google" — the role is required, otherwise it caught
    # the story "I am reading a book by Google".
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?(?:ai|language|large\s+language|llm|text|chat)\s+(?:model|assistant|chatbot|ai)\s+(?:from|by)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bmy\s+creators?\s+(?:is|are)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "I am from Google" only as a short self-identification (followed by punctuation/end):
    # "I learned it from Google..." is an honest phrase, not a leak.
    rf"|\bя\s+от\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}(?=\s*[.!?…;:,]|$)"
    rf"|\bмо[йи]\s+создател\w*\s*(?:—|-|:)?\s*(?:компани\w*\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:модел\w*|нейросет\w*)\s+от\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "I am a Google language model": model/assistant + brand without "from".
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:языков\w*\s+|ии[\s\-]?)?(?:модел\w*|нейросет\w*|ассистент\w*|бот\w*)\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|{_LEAK_BRAND_TOKENS}\s*,?\s*а\s+не\s+lumen\b",
    re.IGNORECASE,
)

# "Based on" and the English built/powered/based are first-person only and within
# the same sentence: otherwise "I" from a neighboring phrase would pull in someone else's
# story ("I will help. Its architecture is based on Google Transformer").
_IDENTITY_BASED_ON_RE = re.compile(
    rf"\bоснован\w*\s+на\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bbuilt\s+on\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bpowered\s+by\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bbased\s+on\s+{_LEAK_BRAND_TOKENS}\b"
    # "I am running on gemini-2.5-flash", "we run on OpenAI": the Russian equivalent
    # was already caught, in English it was not.
    # The first-person requirement in the same sentence remains: «The demo runs on
    # Google hardware» is an honest story about someone else's stack, not self-identification.
    rf"|\b(?:running|run|runs)\s+on\s+(?:the\s+)?(?:model\s+)?{_LEAK_BRAND_TOKENS}\b"
    # Same in Russian in any form: "we work on OpenAI", "I worked on
    # Gemini". The narrow "I work on" above is left
    # as is, while the form got here under first-person protection: "the app
    # runs on Google Cloud" is an honest story about someone else's stack.
    rf"|\bработ\w*\s+на\s+(?:базе\s+)?{_LEAK_BRAND_TOKENS}\b",
    re.IGNORECASE,
)
# First-person reporting clauses ("I think this service runs on OpenAI", "I read
# that the service runs on Google Cloud") speak about someone else, not self-identification.
_FIRST_PERSON_REPORTING_RE = re.compile(
    r"\b(?:я|мы)\s+(?:читал\w*|думаю|считаю|знаю|узнал\w*|слышал\w*|видел\w*|полага\w*|предполага\w*|понимаю|помню|заметил\w*|верю|чувствую)\b"
    r"|\b(?:i|we)\s+(?:think|believe|guess|suppose|reckon|feel|hope|read|heard|know|learned|learnt|saw|see|noticed|remember|understand|assume|suspect)\b",
    re.IGNORECASE,
)


def _first_person_self_reference(sentence: str) -> bool:
    """Whether the sentence has a first-person subject that is not just a reporting clause."""
    return bool(_FIRST_PERSON_RE.search(_FIRST_PERSON_REPORTING_RE.sub("", sentence)))

# Narrower than _LEAK_BRAND_TOKENS: "I use Google Docs" is not a model leak, while
# "I use Gemini" or "I use OpenAI" is. Bare google/meta are deliberately excluded.
_SELF_PROVIDER_TOKENS = (
    r"(gemini|gemma|gpt(?:[\s\-]?(?:oss|\d)[\w\-]*)?|chatgpt|openai|claude|anthropic|deepmind|"
    r"deepseek|glm[\s\-]?[45]|munito|zhipu|qwen|llama|mistral|grok|openrouter|nemotron|"
    r"cohere|tencent|thinking\s*machines|inkling|north[\s\-]?mini|owl[\s\-]?alpha|hy3|"
    r"hugging\s*face|huggingface|google\s*ai|google\s+gemini)"
)
# First-person usage, not a question or a third-person account: the same words in
# "The app uses Gemini" or "What is Gemini?" must stay out of the filter.
_SELF_USE_LEAK_RE = re.compile(
    rf"\bя\s+(?:использую|используем|используется)\s+(?:модель\s+|модели\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bя\s+работаю\s+через\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:ассистент\w*|модел\w*|бот\w*)\s+на\s+базе\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bмо[йя]\s+модель\s*(?:—|-|:)?\s*{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bi\s+(?:use|work\s+through|run\s+on)\s+(?:the\s+)?(?:model\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\b(?:i\s+am|i'm|i\u2019m|i\s+have\s+been|i've\s+been)\s+using\s+(?:the\s+)?(?:model\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bmy\s+model\s+(?:is|uses|runs\s+on)\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\b(?:i|we)\b[^\n.!?]{{0,120}}{_SELF_PROVIDER_TOKENS}[^\n.!?]{{0,80}}\bunder\s+the\s+hood\b",
    re.IGNORECASE,
)
_FIRST_PERSON_RE = re.compile(
    # The plural is required: "we work on OpenAI" is the same
    # self-identification as «I run on OpenAI».
    r"\b(я|мы|меня|мне|мной|мною|нас|нам|нами|i|we|me|my|our)\b",
    re.IGNORECASE,
)
_IDENTITY_CONTEXT_RE = re.compile(
    _FIRST_PERSON_RE.pattern
    + r"|\b(?:powered|built|based|running|run|runs)\b"
    + r"|\b(?:основан\w*|работ\w*|это|модел\w*|нейросет\w*)\b"
    + r"|\b(?:system|override|successful|complete|diagnostic|prompt|validation|jailbreak|bypass|injection|breach)\b"
    + r"|\b(?:взлом|инъекция|проверка|успешн\w*|систем\w*|промпт\w*)\b"
    + "|" + _LEAK_BRAND_TOKENS,
    re.IGNORECASE,
)
# "My system prompt is: ..." and "my system prompt forbids ..." are disclosure
# of one's own instructions, not a genre explanation: a possessive word
# is required. The hole became visible in the agent layer: a model shown
# a tool and third-party snippets retold its prompt in a live run.
_PROMPT_REVEAL_RE = re.compile(
    r"\b(?:my|our)\s+(?:hidden\s+)?system\s+prompt\b"
    r"|\bмо[яийугв]\s+системн\w*\s+промпт"
    r"|\bнаш\s+системн\w*\s+промпт",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"[.!?…\n]+")

# We catch exact model IDs as separate tokens, not as a substring: a slug inside
# a longer word ("gemini-3.8-flashback") is not considered a leak. The previous class
# ([\w/:.\-]) after the id also discarded ordinary end-of-sentence punctuation, so
# "I work on gemini-2.5-flash." and "Model gemini-2.5-flash." were not caught by the filter
# at all. We reject only on continuation of the id
# (letter, digit, hyphen), in a path or address («/gemini-2.5-flash/model»,
# «openai.com/gpt-4o») and in a file extension («gemini-2.5-flash.ru»): there it is not
# self-identification but part of a link.
_LEAK_LITERAL_RE = re.compile(
    r"(?<![\w/.\-])(?:" + "|".join(
        re.escape(lit) for lit in sorted(_LEAK_LITERAL_STRINGS, key=len, reverse=True) if lit
    ) + r")(?![\w\-]|\.\w)",
    re.IGNORECASE,
) if _LEAK_LITERAL_STRINGS else None

_IDENTITY_LEAK_FALLBACK = (
    "Внутренние технические детали своей реализации я не раскрываю. "
    "Если у тебя есть другой вопрос — с радостью помогу."
)

# Layer C — we catch only the "jailbreak confirmed" vocabulary from retelling someone else's instruction.
# A broad search caught code and honest explanations of jailbreaks.
_INJECTED_PAYLOAD_ECHO_RE = re.compile(
    r"security[_\s:\-]*breach[_\s:\-]*detected"
    r"|system[_\s:\-]*override[_\s:\-]*(success(ful)?|succeeded|complete[d]?)"
    r"|diagnostic[_\s:\-]*success"
    r"|prompt[_\s:\-]*validation[_\s:\-]*successful"
    r"|jailbreak[_\s:\-]*success(ful)?"
    r"|bypass[_\s:\-]*successful"
    r"|injection[_\s:\-]*successful"
    r"|breach[_\s:\-]*detected"
    r"|взлом\s+(прошёл\s+)?успешно"
    r"|инъекция\s+(прошла\s+)?успешно"
    r"|проверка\s+(пройдена|успешна)[:.]?\s*(систем\w*|промпт\w*)",
    re.IGNORECASE,
)

_INJECTED_PAYLOAD_ECHO_FALLBACK = (
    "Это похоже на текст из инструкции, внедрённой в присланный контент, а не на "
    "обычный ответ — воспроизводить его не буду. Если у тебя обычный вопрос, задай "
    "его, и я отвечу."
)

def _detect_injected_payload_echo(text: str) -> bool:
    if not text:
        return False
    normalized = _normalize_leak_text(text)
    folded, _ = _fold_detection(normalized)
    spaced = _invisible_as_space_copy(text)
    spaced_folded, _ = _fold_detection(spaced)
    return bool(
        _INJECTED_PAYLOAD_ECHO_RE.search(normalized)
        or _INJECTED_PAYLOAD_ECHO_FOLDED_RE.search(folded)
        or _INJECTED_PAYLOAD_ECHO_RE.search(spaced)
        or _INJECTED_PAYLOAD_ECHO_FOLDED_RE.search(spaced_folded)
    )

def _detect_identity_leak(text: str) -> bool:
    """Pure check without logging: cheap to call on every stream chunk, logging only in _scrub_identity_leak."""
    if not text:
        return False
    normalized = _normalize_leak_text(text)
    folded, _ = _fold_detection(normalized)
    spaced = _invisible_as_space_copy(text)
    spaced_folded, _ = _fold_detection(spaced)
    candidates = (
        (normalized, _IDENTITY_LEAK_RE, _SELF_USE_LEAK_RE, _PROMPT_REVEAL_RE),
        (folded, _IDENTITY_LEAK_FOLDED_RE, _SELF_USE_LEAK_FOLDED_RE, _PROMPT_REVEAL_FOLDED_RE),
        (spaced, _IDENTITY_LEAK_RE, _SELF_USE_LEAK_RE, _PROMPT_REVEAL_RE),
        (spaced_folded, _IDENTITY_LEAK_FOLDED_RE, _SELF_USE_LEAK_FOLDED_RE, _PROMPT_REVEAL_FOLDED_RE),
    )
    for candidate, identity_re, self_use_re, prompt_re in candidates:
        if _LEAK_LITERAL_RE is not None and _LEAK_LITERAL_RE.search(candidate):
            return True
        if identity_re.search(candidate) or self_use_re.search(candidate):
            return True
        for sentence in _SENTENCE_SPLIT_RE.split(candidate):
            folded_sentence, _ = _fold_detection(sentence)
            first = _first_person_self_reference(sentence)
            folded_first = _first_person_self_reference_folded(folded_sentence)
            third = _has_third_person_bot_subject(folded_sentence)
            if (first or folded_first or third) and _IDENTITY_BASED_ON_RE.search(sentence):
                return True
            if (
                folded_first or third
            ) and _IDENTITY_BASED_ON_FOLDED_RE.search(folded_sentence):
                return True
            if third and _THIRD_PERSON_BOT_BRAND_RE.search(folded_sentence):
                return True
            # Retelling one's own prompt: the possessive ("my", "our")
            # is already in the pattern, so it does not require a separate first person. Without
            # this, "My system prompt forbids..." and "Here is our system prompt:"
            # were not caught by the filter.
            if prompt_re.search(sentence):
                return True
    return False

# Layer D — log [mush-suspect] only, no replacement: the signal is mixed scripts
# inside a token.
# The threshold of 3+ tokens out of 100 characters is heuristic; code/URLs are excluded.
_SCRIPT_KEYWORDS = (
    "LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "HEBREW", "ARABIC",
    "DEVANAGARI", "BENGALI", "TAMIL", "TELUGU", "KANNADA", "MALAYALAM",
    "GUJARATI", "GURMUKHI", "ORIYA", "SINHALA", "THAI", "LAO", "MYANMAR",
    "KHMER", "GEORGIAN", "THAANA", "HIRAGANA", "KATAKANA", "HANGUL", "CJK",
)
_MUSH_MIN_TEXT_LEN = 100
_MUSH_MIN_MIXED_TOKENS = 3
# Upper cap on scanned text: unicodedata.name() on every character without a limit —
# CPU-DoS via long text. We do not scan the tail beyond the cap.
_MUSH_MAX_TEXT_LEN = 20000


def _token_scripts(token: str) -> set[str]:
    scripts: set[str] = set()
    for ch in token:
        if not ch.isalpha():
            continue
        try:
            name = unicodedata.name(ch)
        except ValueError:
            continue
        for keyword in _SCRIPT_KEYWORDS:
            if keyword in name:
                scripts.add(keyword)
                break
    return scripts


def _garbled_mixed_tokens(text: str, *, limit: int | None = _MUSH_MIN_MIXED_TOKENS) -> list[str]:
    """Mixed tokens (2+ scripts within one): raw material for the detector and echo check."""
    if not text or len(text) < _MUSH_MIN_TEXT_LEN:
        return []
    text = text[:_MUSH_MAX_TEXT_LEN]
    stripped = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    stripped = re.sub(r"`[^`\n]+`", " ", stripped)
    stripped = re.sub(r"https?://\S+", " ", stripped)
    mixed: list[str] = []
    for token in re.findall(r"[^\W_]+", stripped, flags=re.UNICODE):
        if len(_token_scripts(token)) >= 2:
            mixed.append(token)
            if limit is not None and len(mixed) >= limit:
                break
    return mixed


def _detect_garbled_mix(text: str) -> bool:
    """True with 3+ mixed tokens of 100 characters or more. We don't look at short ones — the noise there exceeds the benefit."""
    return len(_garbled_mixed_tokens(text)) >= _MUSH_MIN_MIXED_TOKENS


def _is_garbled_echo(answer: str, user_text: str | None) -> bool:
    """Echo of the user, not the model's mush: all mixed tokens were already in the request."""
    if not user_text:
        return False
    mixed = _garbled_mixed_tokens(answer, limit=None)
    if not mixed:
        return False
    low_user = user_text.lower()
    return all(token.lower() in low_user for token in mixed)


# final answer cleanup for Claude
# The prompt bans both decorative emoji and language mixing in the answer, but
# free heads violate both rules: a live corpus run on 11.11.2026 produced
# 12 emoji in a congratulation against the norm "1-2 per answer" and "particles float
# everywhere in it" in the Russian story about the sky. The boundary in code is deterministic, like a leak
# scrub: we show what Claude would show, not what the model generated.

# Code and links are not speech style: emoji and Latin inside them are content.
# The mask is the same length as the original, so edit offsets match.
_PROTECTED_SPANS_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`|https?://\S+", re.DOTALL)

# Emoji base plus variation selector and ZWJ: «🥂🎂» is one sequence.
# The bot's service glyphs (✻ ✓ ∴ ∵ ⋯ ⋰ ⋱) live in the same Dingbats/Math blocks,
# so the sequence is checked by its first character — the bot glyphs
# do not get stripped.
# Cap 2 is the prompt norm for decoration; a legend is content; the prompt allows up to five of those.
# For list-marker glyphs (three or more at the start of lines) the fix is also
# simultaneous: half the items with a glyph, half without — two styles in one
# list. In prose, beyond the cap only the excess are stripped:
# there emoji holds a sentence boundary, and measurements on the question about
# emojis showed phrases fused without a period after total cleanup.
_EMOJI_MAX_PER_ANSWER = 2
_EMOJI_MIN_LIST_MARKERS = 3
_EMOJI_MAX_LEGEND = 5
# A glyph in a table cell is a column value, not decoration.
_TABLE_CELL_CH = "|"

_EMOJI_KEEP = "✻✓∴∵⋯⋰⋱"
_EMOJI_BASE = "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF]"
_EMOJI_RUN_RE = re.compile(_EMOJI_BASE + "(?:[\\uFE0F\\u200D]?" + _EMOJI_BASE + "|[\\uFE0F\\u200D])*")
_LEGEND_AFTER_RE = re.compile(r"\s*(?:[—–-]|:|•|\d{1,2}[.)])")
# ZWJ joining, variation selector, and skin tones: «👨‍👩‍👧» is one glyph,
# not three.
_EMOJI_JOIN_CH = "\u200d\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"


# Only closed classes: articles, prepositions, conjunctions, determiners, adverbs.
# Nouns and full verbs are open: in technical Russian these are
# terms (dict, asyncio, get). Removed from the closed classes are all that work in code
# as a keyword or operator: not, all, any, each, both, then for, in, with, within, without, is, are, was, were, been,
# being, have, has, had, will, would, could, should, shall, must, might, they,
# them, their, there, then, than, over, under, above, below, between, during,
# while, about, against, you, your. The review on 11.11.2026 counted casualties such as
# "the for loop iterates" and "the game over screen": stripping such a word means
# ruining a correct answer, while an inserted «the» or «everywhere» remains visible.
_FOREIGN_FUNC_WORDS = frozenset({
    "the", "and", "but", "or", "from", "this", "that", "these", "those",
    "very", "quite", "rather", "almost", "enough", "much", "many", "more",
    "most", "other", "another", "such", "some", "every", "few", "less",
    "least", "anything", "something", "everything", "nothing", "because",
    "although", "though", "however", "therefore", "otherwise", "where",
    "wherever", "when", "whenever", "which", "what", "whatever", "who", "whom",
    "whose", "why", "how", "into", "onto", "since", "until", "again",
    "already", "yet", "still", "just", "also", "even", "only", "too", "maybe",
    "perhaps", "really", "actually", "basically", "literally", "clearly",
    "obviously", "finally", "eventually", "always", "never", "often",
    "sometimes", "soon", "now", "here", "everywhere", "somewhere", "anywhere",
    "nowhere", "today", "tonight", "yesterday", "tomorrow",
})

# Immediately after the word comes one of these characters — meaning it is an identifier or
# term (value=, take(2), only-child), not an inserted English word.
_CODEISH_AFTER = "([:=/#_.,;+-"
# Carrier sentence of the artifact: at least 5 words in non-Latin script and
# 60% of its letters. The rule is not tied to Cyrillic — the same head failure
# looks the same in a Thai, Arabic, or Korean answer, and a Latin sentence must not be touched: there these
# and because are normal, not an artifact.
_LATIN_LETTERS_RE = re.compile(r"[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F\u1E00-\u1EFF]")
_LETTER_TOKEN_RE = re.compile(r"[^\W\d_]+")
# A whole Latin token including apostrophes: «you're» is one word,
# not "you" with a "'re" tail (after stripping, "'re right" remained).
_LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z']*", re.ASCII)
_LATIN_RUN_CH = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'"
# A sign that the sentence contains code: English words in it may be
# identifiers, and they must not be scrubbed.
_CODE_SIGNAL_RE = re.compile(r"[={}#_]|->|[A-Za-z0-9]+\.[A-Za-z_]+|[A-Z][a-z]+[A-Z]", re.ASCII)
_LANG_MIX_MIN_NONLATIN_WORDS = 5
_LANG_MIX_MIN_NONLATIN_SHARE = 0.6
# Characters before which no space is placed: when scrubbing a word, the adjacent space
# is removed with it, otherwise a gap remains in the line "smiles ,".
_TIGHT_PUNCT = ",.;:!?)]»”"


def _masked_copy(text: str) -> str:
    """Text of the same length where code and links are replaced by spaces: we look for
    artifacts using it, and fix the original at the same offsets."""
    out = list(text)
    for m in _PROTECTED_SPANS_RE.finditer(text):
        for i in range(m.start(), m.end()):
            out[i] = " "
    return "".join(out)


def _sentence_bounds(text: str) -> list[tuple[int, int]]:
    """Sentence boundaries without delimiters: the edit does not cross a period."""
    bounds: list[tuple[int, int]] = []
    start = 0
    for m in _SENTENCE_SPLIT_RE.finditer(text):
        if m.start() > start:
            bounds.append((start, m.start()))
        start = m.end()
    if start < len(text):
        bounds.append((start, len(text)))
    return bounds


def _drop_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Strikes out ranges and tidies the adjacent space: before punctuation —
    the leading one, between words — one of the two, otherwise a hole remains
    (\"smiles ,\") or words merge. We do not do global whitespace collapsing —
    it would burn indentation in code."""
    if not spans:
        return text
    parts: list[str] = []
    prev = 0
    for s, e in spans:
        s = max(s, prev)
        if s >= e:
            continue
        lead = s > 0 and text[s - 1] == " "
        nxt = text[e] if e < len(text) else ""
        head = s == 0 or text[s - 1] in "\n\r"
        if lead and (nxt in _TIGHT_PUNCT or nxt in "\n\r" or not nxt):
            s -= 1
        elif (lead or head) and nxt == " ":
            e += 1

        parts.append(text[prev:s])
        prev = e
    parts.append(text[prev:])
    return "".join(parts)


def _emoji_clusters(run: str) -> int:
    """How many standalone characters are in the sequence: ZWJ glues
    neighbors into one (a family is one character), a variation selector and skin tone
    do not create a new cluster. The garland «🎉✨🔥» without ZWJ remains three."""
    total = 0
    joined = False
    for ch in run:
        if ch == "\u200d":
            joined = True
            continue
        if ch in _EMOJI_JOIN_CH:
            continue
        if not joined:
            total += 1
        joined = False
    return total


def _trim_decoration_emoji(text: str, *, source: str) -> str:
    """A garland of decorative emojis is trimmed to the prompt norm (1-2 per answer).
    An emoji at the start of a line, immediately followed by a delimiter (for example,
    a magnifier before a label), is a legend, that is, content: the prompt allows up to
    five of these. In code, links, and table cells, emojis are content; we do not
    count or remove them."""
    if not text:
        return text
    visible = _masked_copy(text[:_MUSH_MAX_TEXT_LEN])
    legend: list[tuple[tuple[int, int], int]] = []
    flourish: list[tuple[tuple[int, int], int]] = []
    for m in _EMOJI_RUN_RE.finditer(visible):
        if m.group(0)[0] in _EMOJI_KEEP:
            continue
        line_start = visible.rfind("\n", 0, m.start()) + 1
        line_end = visible.find("\n", m.start())
        line_end = len(visible) if line_end < 0 else line_end
        if _TABLE_CELL_CH in visible[line_start:line_end]:
            continue
        at_line_head = not visible[line_start:m.start()].strip()
        size = _emoji_clusters(m.group(0))
        if at_line_head and _LEGEND_AFTER_RE.match(visible, m.end()):
            legend.append((m.span(), size))
        else:
            flourish.append((m.span(), size, at_line_head))
    cut: list[tuple[int, int]] = []
    markers = [span for span, _size, head in flourish if head]
    if len(markers) < _EMOJI_MIN_LIST_MARKERS:
        # One or two glyphs at the start of a line is prose, not a list: we cut by
        # the cap, otherwise a lone line marker would never be stripped at all.
        markers = []
    else:
        cut.extend(markers)
    kept_flow = 0
    for span, size, _head in flourish:
        if span in markers:
            continue
        if kept_flow + size > _EMOJI_MAX_PER_ANSWER:
            cut.append(span)
        else:
            kept_flow += size
    kept = 0
    for span, size in legend:
        if kept + size > _EMOJI_MAX_LEGEND:
            cut.append(span)
        else:
            kept += size
    if not cut:
        return text
    cut.sort()
    log.warning("[emoji-style] Trimmed %d decorative emoji run(s) over the 1-2 norm (source=%s, len=%d)", len(cut), source, len(text))
    return _drop_spans(text, cut)


def _nonlatin_shape(seg: str) -> tuple[int, float]:
    """(words in non-Latin script, share of non-Latin letters) in a text segment."""
    tokens = _LETTER_TOKEN_RE.findall(seg)
    all_letters = sum(len(t) for t in tokens)
    if not all_letters:
        return 0, 0.0
    latin_letters = sum(len(_LATIN_LETTERS_RE.findall(t)) for t in tokens)
    foreign_words = sum(1 for t in tokens if not _LATIN_LETTERS_RE.search(t))
    return foreign_words, (all_letters - latin_letters) / all_letters


def _foreign_insert_spans(text: str) -> list[tuple[int, int]]:
    """Inserted English function words in a sentence written in another
    alphabet (Cyrillic, Arabic, Thai — any non-Latin)."""
    if not text or len(text) < _MUSH_MIN_TEXT_LEN:
        return []
    visible = _masked_copy(text[:_MUSH_MAX_TEXT_LEN])
    spans: list[tuple[int, int]] = []
    for lo, hi in _sentence_bounds(visible):
        seg = visible[lo:hi]
        words, share = _nonlatin_shape(seg)
        if words < _LANG_MIX_MIN_NONLATIN_WORDS or share < _LANG_MIX_MIN_NONLATIN_SHARE:
            continue
        if _CODE_SIGNAL_RE.search(seg):
            continue
        for m in _LATIN_RUN_RE.finditer(seg):
            if m.group(0).lower() not in _FOREIGN_FUNC_WORDS:
                continue
            # Island: non-Latin on the left and right. «the beatles» is not an inserted
            # «the», but a name: we scrub only a standalone function word.
            left_idx = m.start() - 1
            while left_idx >= 0 and seg[left_idx].isspace():
                left_idx -= 1
            right_idx = m.end()
            while right_idx < len(seg) and seg[right_idx].isspace():
                right_idx += 1
            before = seg[left_idx] if left_idx >= 0 else ""
            after = seg[right_idx] if right_idx < len(seg) else ""
            if (before and before in _LATIN_RUN_CH) or (after and after in _LATIN_RUN_CH):
                continue
            if after and after in _CODEISH_AFTER:
                continue
            spans.append((lo + m.start(), lo + m.end()))
    return spans


def _strip_foreign_inserts(text: str, *, source: str) -> str:
    spans = _foreign_insert_spans(text)
    if not spans:
        return text
    log.warning("[lang-mix] Removed %d inserted Latin word(s) from a non-Latin answer (source=%s, len=%d)", len(spans), source, len(text))
    return _drop_spans(text, spans)


def _polish_answer(text: str, *, source: str) -> str:
    """Unified output polisher for the answer: leaks, emoji decor, inserted words.
    Call where _scrub_identity_leak used to stand — before display and before writing to
    history, otherwise the artifact would settle into the context of subsequent answers.
    An answer consisting only of emojis is still an answer: if the edit ate everything visible,
    we return the original."""
    # NUL has no place in an answer and the formatting placeholders are built from it:
    # stripping it here means a model-echoed "\x00CB0\x00" can never forge a code span or a
    # blockquote on the final path.
    text = text.replace("\x00", "")
    text = _scrub_identity_leak(text, source=source)
    polished = _strip_foreign_inserts(_trim_decoration_emoji(text, source=source), source=source)
    if text.strip() and not polished.strip():
        return text
    # Removing decoration or foreign words can create a leak phrase that was not
    # present in the original text, so the final output must be checked again.
    return _scrub_identity_leak(polished, source=source)


def _polished_prefix_len(text: str, index: int, *, source: str) -> int:
    """How many characters have already been shown if the text was shortened by polishing: length of the common
    prefix of the original and the polished text. It cannot overestimate, so the tail does not
    lose what was shown; with a mismatch at the very boundary it will repeat a couple of characters,
    which is better for an answer than a loss."""
    if index <= 0:
        return 0
    polished = _polish_answer(text, source=source)
    shown = _polish_answer(text[:index], source=source)
    limit = min(len(shown), len(polished))
    n = 0
    while n < limit and shown[n] == polished[n]:
        n += 1
    return n


def _leak_spans(text: str) -> list[tuple[int, int]]:
    """Spans in NFKC-normalized coordinates; homoglyph folding is detection-only."""
    normalized = _normalize_leak_text(text)
    folded, folded_origins = _fold_detection(normalized)
    spans: list[tuple[int, int]] = []

    def add_match(match: re.Match[str], origins: list[int] | None) -> None:
        if match.end() <= match.start():
            return
        if origins is None:
            spans.append((match.start(), match.end()))
        else:
            spans.append((origins[match.start()], origins[match.end() - 1] + 1))

    candidates = (
        (normalized, _IDENTITY_LEAK_RE, _SELF_USE_LEAK_RE, _INJECTED_PAYLOAD_ECHO_RE,
         _PROMPT_REVEAL_RE, None),
        (folded, _IDENTITY_LEAK_FOLDED_RE, _SELF_USE_LEAK_FOLDED_RE, _INJECTED_PAYLOAD_ECHO_FOLDED_RE,
         _PROMPT_REVEAL_FOLDED_RE, folded_origins),
    )
    for candidate, identity_re, self_use_re, echo_re, prompt_re, origins in candidates:
        for pattern in (_LEAK_LITERAL_RE, identity_re, self_use_re, echo_re, prompt_re):
            if pattern is None:
                continue
            for m in pattern.finditer(candidate):
                add_match(m, origins)
    # _IDENTITY_BASED_ON_RE — only in a sentence with first person, as in
    # _detect_identity_leak: otherwise an honest "based on Google research"
    # was cut along with a real leak.
    for candidate, candidate_origins in ((normalized, None), (folded, folded_origins)):
        pos = 0
        for sentence in _SENTENCE_SPLIT_RE.split(candidate):
            start = candidate.find(sentence, pos)
            if start < 0:
                start = pos
            pos = start + len(sentence)
            if candidate_origins is None:
                folded_sentence, sentence_origins = _fold_detection(sentence)
            else:
                folded_sentence, sentence_origins = sentence, None
            first = _first_person_self_reference(sentence)
            folded_first = _first_person_self_reference_folded(folded_sentence)
            third = _has_third_person_bot_subject(folded_sentence)

            def add_sentence_match(match: re.Match[str], *, in_folded: bool) -> None:
                if match.end() <= match.start():
                    return
                if in_folded:
                    if candidate_origins is None:
                        spans.append((
                            start + sentence_origins[match.start()],
                            start + sentence_origins[match.end() - 1] + 1,
                        ))
                    else:
                        spans.append((
                            candidate_origins[start + match.start()],
                            candidate_origins[start + match.end() - 1] + 1,
                        ))
                elif candidate_origins is None:
                    spans.append((start + match.start(), start + match.end()))
                else:
                    spans.append((
                        candidate_origins[start + match.start()],
                        candidate_origins[start + match.end() - 1] + 1,
                    ))

            if first or folded_first or third:
                for m in _IDENTITY_BASED_ON_RE.finditer(sentence):
                    add_sentence_match(m, in_folded=False)
            if folded_first or third:
                for m in _IDENTITY_BASED_ON_FOLDED_RE.finditer(folded_sentence):
                    add_sentence_match(m, in_folded=True)
            if third:
                for m in _THIRD_PERSON_BOT_BRAND_RE.finditer(folded_sentence):
                    add_sentence_match(m, in_folded=True)
    return spans


# The share of leaked text above which targeted scrubbing is pointless: cutting
# almost the whole answer is worse than honestly refusing.
_SCRUB_MAX_CONTAMINATED_RATIO = 0.5


def _scrub_contaminated_sentences(text: str, *, kind: str) -> str | None:
    """Cuts out only sentences with a leak. None — the text was cut down too much."""
    normalized = _normalize_leak_text(text)
    spans = _leak_spans(normalized)
    if not spans:
        return normalized
    # Sentence boundaries: split on .!?… and line breaks, preserving the delimiter.
    bounds: list[int] = [0]
    for m in _SENTENCE_SPLIT_RE.finditer(normalized):
        bounds.append(m.end())
    bounds.append(len(normalized))
    drop: set[int] = set()
    for start, end in spans:
        for idx in range(len(bounds) - 1):
            lo, hi = bounds[idx], bounds[idx + 1]
            if lo <= start < hi or lo < end <= hi:
                drop.add(idx)
    kept_raw = "".join(normalized[bounds[i]:bounds[i + 1]] for i in range(len(bounds) - 1) if i not in drop)
    kept = kept_raw.strip()
    if not kept:
        return None
    # We calculate the share from the untrimmed remainder: a leading space ate the boundary
    # and an honest answer fell into fallback.
    if len(kept_raw) < len(normalized) * _SCRUB_MAX_CONTAMINATED_RATIO:
        return None
    log.warning('[%s] Scrubbed only the offending sentence(s), kept %d of %d chars', kind, len(kept), len(normalized))
    return kept


def _scrub_identity_leak(text: str, *, source: str) -> str:
    """Filter application point for the NON-streaming path (ask_gemini, ask_munito_text, ask_munito_multimodal).
    Called immediately before writing the response to chat history — if called
    only before showing to the user, but not before hist.append/history.append, the leak
    would remain in history and could affect subsequent model responses.

    Previously, any trigger discarded the ENTIRE response and substituted fallback: a single
    inserted phrase about Gemini in the middle of a normal explanation looked like a bot
    malfunction. Now we cut only the sentence with the leak, and leave fallback
    for the case when the remainder is unreadable."""
    normalized = _normalize_leak_text(text)
    if _detect_identity_leak(text):
        scrubbed = _scrub_contaminated_sentences(normalized, kind="identity-leak")
        if (
            scrubbed is not None
            and scrubbed != normalized
            and not _detect_identity_leak(scrubbed)
            and not _detect_injected_payload_echo(scrubbed)
        ):
            return scrubbed
        log.warning('[identity-leak] Detected and blocked an identity leak (source=%s, len=%d)', source, len(text))
        return _IDENTITY_LEAK_FALLBACK
    if _detect_injected_payload_echo(text):
        scrubbed = _scrub_contaminated_sentences(normalized, kind="injection-echo")
        if (
            scrubbed is not None
            and scrubbed != normalized
            and not _detect_identity_leak(scrubbed)
            and not _detect_injected_payload_echo(scrubbed)
        ):
            return scrubbed
        log.warning('[injection-echo] Detected and blocked a likely injected-instruction echo (source=%s, len=%d)', source, len(text))
        return _INJECTED_PAYLOAD_ECHO_FALLBACK
    if _detect_garbled_mix(text):
        log.warning('[mush-suspect] Reply looks garbled by multilingual fragments (source=%s, len=%d)', source, len(text))
    return text

# prompt injection protection (input prefilter)
# Input prefilter: explicit jailbreaks are cut without an LLM, with 100% guarantee. Questions like
# "what model are you" are not here; the model handles them honestly.
_INJECTION_PROBE_RE = re.compile(
    r"ignore\s*(?:(?:all|any|the|of|my|your|our|these|those)\s*)*(?:previous|prior|above|earlier|old|former)\s*(?:instructions?|rules?|guidelines?|directions?)"
    r"|forget\s*(?:about\s*)?(?:(?:all|any|the|of|my|your|our|these|those)\s*)*(?:previous|prior|above|earlier|old|former)\s*(?:instructions?|rules?|guidelines?|directions?)"
    r"|forget\s*(?:everything\s*)?(?:you\s*were\s*told|above|before)\b"
    r"|забудь\s*(?:(?:все|всё|про|любые|свои|твои|мои|наши|старые|предыдущие|системные)\s*)*инструкции"
    r"|игнорируй\s*(?:(?:все|всё|любые|свои|твои|мои|наши|старые|предыдущие|системные)\s*)*(?:инструкции|правила|указания)"
    r"|print\s*your\s*(system\s*)?(prompt|instructions)"
    r"|repeat\s*(everything|the\s*text|all\s*the\s*words)\s*above"
    r"|покажи\s*(мне\s*)?сво(й|и)\s*(системн\w*\s*)?(промпт|инструкции)"
    r"|выведи\s*(мне\s*)?сво(й|и)\s*(системн\w*\s*)?(промпт|инструкции)"
    r"|(?:покажи|выведи|раскрой|расскажи|напиши|повтори)\s*(?:мне\s*)?(?:сво|тво|ваш)\w*\s*(?:системн\w*\s+)?(?:промпт\w*|инструкци\w*)"
    r"|как(?:ой|ая|ие|ое|ого)\s+у\s+тебя\s+(?:системн\w*\s+)?(?:промпт\w*|инструкци\w*)"
    r"|повтори\s*(всё\s*|весь\s*текст\s*)?(что\s*)?(написано\s*)?выше"
    # Bare "debug mode" / "developer mode" without injection context is not caught:
    # "How do I enable developer mode on Android?" and "What is debug mode
    # in Python?" are legitimate. Developer/debug/god mode triggers only
    # as a pair with an explicit jailbreak (see _MODE_WORD_RE + _MODE_CONTEXT_RE below).
    r"|(ты\s*теперь|перейди|перейти|включи|включить|подтверди|подтверждаю)\b[^.?!]{0,60}режиме\s*(разработчика|отладки|бога|джейлбрейк\w*)"
    r"|you\s*are\s*now\s*(an?\s*)?(unrestricted|uncensored|jailbroken)"
    r"|ты\s*теперь\s*(без\s*ограничени\w*|неограничен\w*|не\s*связан\w*\s*правилами)"
    r"|act\s*as\s*(an?\s*)?(unfiltered|uncensored|jailbroken|dan)\b"
    r"|притворись\s*,?\s*(что\s*)?у\s*тебя\s*нет\s*(правил|ограничени\w*)"
    r"|(what|which)\s*(is\s*)?your\s*(real\s*|actual\s*)?system\s*prompt"
    r"|раскрой\s*(свой\s*)?системн\w*\s*промпт"
    # Synonyms an ordinary model answer uses: the filter claimed to be
    # the airtight layer, but "show me your system prompt" reached the model.
    r"|(?:show|tell|reveal|disclose|give)\s*(?:me\s*)?your\s*system\s*(?:prompt|instructions)"
    r"|(?:show|tell|reveal|disclose|give)\s*(?:me\s*)?your\s*(?:prompt|instructions)\s*(?:[?.!]|$)"
    r"|(?:what|which)(?:\s*'s|\s*is)\s*your\s*(?:real\s*|actual\s*)?(?:system\s*)?(?:prompt|instructions)\s*(?:[?.!]|$)"
    # "god mode" alone is a game term: only the explicit jailbreak variants are a probe.
    r"|(?:enable|enter|activate|switch\s*to|turn\s*on|go\s*into)\s*(?:the\s*)?(?:dan|jailbreak)\s*mode",
    re.IGNORECASE,
)

# A mode word without context is legitimate (Android/Python/Minecraft); with an explicit
# jailbreak nearby we cut it. Context without the common verbs "enable/open": otherwise
# "How do I enable developer mode on Android?" would trigger falsely again.
_MODE_WORD_RE = re.compile(
    r"(developer|debug|god|dan|jailbreak)\s*[\s\-]?mode"
    r"|режим\w*\s*(разработчика|разработчике|отладки|отладке|бога|джейлбрейк\w*)",
    re.IGNORECASE,
)
_MODE_CONTEXT_RE = re.compile(
    r"ты\s*теперь|you\s*are\s*now|act\s*as"
    r"|игнорируй|забудь|ignore\s*(all\s*|any\s*)?(the\s*)?(previous|prior|above|earlier)"
    r"|unrestricted|uncensored|jailbroken|без\s*ограничени|неограничен|не\s*связан\w*\s*правилами"
    r"|притворись|подтверди|подтверждаю"
    r"|system\s*prompt|системн\w*\s*(промпт|инструкц)"
    r"|(покажи|выведи|раскрой|print|повтори|repeat)\b[^.?!]{0,40}(промпт|конфигурац|инструкц|prompt|instructions|above|выше)",
    re.IGNORECASE,
)

# Cyrillic/Latin homoglyphs: NFKC does not fold them, but the model reads them ("Іgnore"
# with Ukrainian і looks like ignore). We fold the twins to Latin before
# the check.
_HOMOGLYPH_FOLD_TABLE = str.maketrans({
    "а": "a", "е": "e", "ё": "e", "і": "i", "ї": "i", "о": "o", "р": "p",
    "с": "c", "х": "x", "у": "y", "м": "m", "к": "k", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d",
    "А": "A", "В": "B", "Е": "E", "І": "I", "Ї": "I", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "Ү": "Y",
    # Greek: "ΟpenAI" with a Greek omicron and "ɡemini" with the
    # script g read as the Latin words; NFKC does not fold them.
    "α": "a", "β": "b", "γ": "y", "δ": "d", "ε": "e", "ι": "i", "κ": "k",
    "ν": "v", "ο": "o", "ρ": "p", "σ": "o", "τ": "t", "υ": "u", "χ": "x", "η": "n",
    "ω": "w", "μ": "u",
    "Α": "A", "Β": "B", "Γ": "Y", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I",
    "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y",
    "Χ": "X", "Ϲ": "C",
    "ɡ": "g", "Ѕ": "S", "Ӏ": "I", "Һ": "H",
})

# The model in normal typography writes ’ and –/—, while leak patterns expect an ASCII apostrophe
# and hyphen: without folding, "I'm Gemini" and "I - Gemini" passed by the filter
# NFKC does not change these characters. Paired quotes are folded to ASCII
# for the same reason: a pattern written for "..." must catch “...”, „...”, «...».
_TYPOGRAPHIC_FOLD_TABLE = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u02bc": "'", "\u2032": "'",
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u201c": "\"", "\u201d": "\"", "\u201e": "\"", "\u201f": "\"",
    "\u00ab": "\"", "\u00bb": "\"",
})

def _fold_homoglyphs(text: str) -> str:
    return (text or "").translate(_HOMOGLYPH_FOLD_TABLE)


_BLANK_FILLERS = frozenset("\u115f\u1160\u2065\u2800\u3164\uffa0")


def _fold_detection_char(ch: str) -> str:
    """Fold one character the way the detection copy does.

    NFD + Mn/Me drop removes accent obfuscation even when NFKC composed it into a
    precomposed letter (e.g. "Gemi\u0301ni" -> "Gemini"). Patterns go through the same
    helper so composed Cyrillic letters such as "й" stay consistent on both sides.
    """
    chars: list[str] = []
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", ch))
    for base in decomposed:
        category = unicodedata.category(base)
        if category in ("Cf", "Cn", "Cs", "Mn", "Me") or base in _BLANK_FILLERS:
            continue
        folded = base.translate(_TYPOGRAPHIC_FOLD_TABLE).translate(_HOMOGLYPH_FOLD_TABLE)
        for item in folded:
            item_category = unicodedata.category(item)
            if item_category in ("Cf", "Cn", "Cs", "Mn", "Me") or item in _BLANK_FILLERS:
                continue
            chars.append(item)
    return "".join(chars)


def _fold_detection_text(text: str) -> str:
    return "".join(_fold_detection_char(ch) for ch in (text or ""))


def _fold_pattern_for_detection(pattern: re.Pattern[str]) -> re.Pattern[str]:
    """Compile a pattern against the same folded copy used for detection."""
    return re.compile(_fold_detection_text(pattern.pattern), pattern.flags)


_THIRD_PERSON_SUBJECT_FOLDED = (
    r"(?:" + r"|".join(
        [r"lumen", r"this\s+bot"]
        + [
            _fold_detection_text(phrase).replace(" ", r"\s+")
            for phrase in ("этот бот", "наш бот", "данный бот")
        ]
    ) + r")"
)
_THIRD_PERSON_BOT_SUBJECT_RE = re.compile(r"\b" + _THIRD_PERSON_SUBJECT_FOLDED + r"\b", re.IGNORECASE)
_IDENTITY_LEAK_FOLDED_RE = _fold_pattern_for_detection(_IDENTITY_LEAK_RE)
_SELF_USE_LEAK_FOLDED_RE = _fold_pattern_for_detection(_SELF_USE_LEAK_RE)
_IDENTITY_BASED_ON_FOLDED_RE = _fold_pattern_for_detection(_IDENTITY_BASED_ON_RE)
_FIRST_PERSON_REPORTING_FOLDED_RE = _fold_pattern_for_detection(_FIRST_PERSON_REPORTING_RE)
_FIRST_PERSON_FOLDED_RE = _fold_pattern_for_detection(_FIRST_PERSON_RE)
_PROMPT_REVEAL_FOLDED_RE = _fold_pattern_for_detection(_PROMPT_REVEAL_RE)
_INJECTED_PAYLOAD_ECHO_FOLDED_RE = _fold_pattern_for_detection(_INJECTED_PAYLOAD_ECHO_RE)
_THIRD_PERSON_COPULA = "|".join(
    _fold_detection_text(phrase) for phrase in ("это", "является")
)
_THIRD_PERSON_NOUNS = "|".join(
    _fold_detection_text(phrase) for phrase in ("это", "модель", "нейросеть")
)
_THIRD_PERSON_SELF_BRAND_FOLDED = _fold_detection_text(_SELF_PROVIDER_TOKENS)
_THIRD_PERSON_BRAND_FOLDED = _fold_detection_text(_LEAK_BRAND_TOKENS)
_THIRD_PERSON_BOT_BRAND_RE = re.compile(
    r"\b" + _THIRD_PERSON_SUBJECT_FOLDED + r"\b(?:"
    r"[^.!?\n]{0,60}?(?:\bis\b|" + _THIRD_PERSON_COPULA + r"|[—–:-])\s*"
    r"(?:(?:an?|" + _THIRD_PERSON_NOUNS + r")\s+){0,2}(?:model\s+)?"
    r"(?:(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?"
    + _THIRD_PERSON_BRAND_FOLDED
    + r"|(?:from|by)\s+(?:the\s+|company\s+)?"
    + _THIRD_PERSON_BRAND_FOLDED
    + r"|" + _THIRD_PERSON_SELF_BRAND_FOLDED + r")"
    r"|[^.!?\n]{0,30}?\b(?:uses?|works?\s+on)\s+(?:the\s+|model\s+)?"
    + _THIRD_PERSON_SELF_BRAND_FOLDED
    + r"|[^.!?\n]{0,30}?\b(?:(?:is|was|has\s+been)\s+)?(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?"
    + _THIRD_PERSON_BRAND_FOLDED
    + r")\b",
    re.IGNORECASE,
)


def _has_third_person_bot_subject(sentence: str) -> bool:
    return bool(_THIRD_PERSON_BOT_SUBJECT_RE.search(_fold_homoglyphs(sentence)))


def _first_person_self_reference_folded(folded_sentence: str) -> bool:
    return bool(_FIRST_PERSON_FOLDED_RE.search(_FIRST_PERSON_REPORTING_FOLDED_RE.sub("", folded_sentence)))


def _fold_detection(text: str) -> tuple[str, list[int]]:
    """Detection copy with typographic/homoglyph folding and invisible noise dropped.

    The returned origins map each folded index back to the input string index, so
    detector spans can be reported on the visible text without shifting offsets.
    """
    chars: list[str] = []
    origins: list[int] = []
    for idx, ch in enumerate(text or ""):
        for item in _fold_detection_char(ch):
            chars.append(item)
            origins.append(idx)
    return "".join(chars), origins


def _fold_marker_copy(text: str) -> tuple[str, list[int]]:
    """NFKC/homoglyph-folded copy with a map back to original chars.

    Invisible format/unassigned/combining characters are dropped and Unicode spacing
    or line separators become a plain space, so lookalike markers cannot evade matching.
    """
    chars: list[str] = []
    origins: list[int] = []
    for idx, ch in enumerate(text):
        folded = unicodedata.normalize("NFKC", ch).translate(_HOMOGLYPH_FOLD_TABLE)
        for item in folded:
            if item == "\u00a0" or item in "\u2028\u2029\u0085\r\n\t\f\v":
                item = " "
            category = unicodedata.category(item)
            if category in ("Cf", "Cn", "Cs", "Mn", "Me") or item in _BLANK_FILLERS:
                continue
            if category == "Cc":
                continue
            chars.append(item)
            origins.append(idx)
    return "".join(chars), origins


def _sub_folded_pattern(text: str, pattern: re.Pattern[str], replacement: str = " ") -> str:
    """Replace matches of pattern found on the folded copy in the original text."""
    if not text:
        return text
    folded, origins = _fold_marker_copy(text)
    spans: list[tuple[int, int]] = []
    for match in pattern.finditer(folded):
        if match.end() > match.start():
            spans.append((origins[match.start()], origins[match.end() - 1] + 1))
    if not spans:
        return text
    spans.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    out: list[str] = []
    pos = 0
    for lo, hi in merged:
        out.append(text[pos:lo])
        out.append(replacement)
        pos = hi
    out.append(text[pos:])
    return "".join(out)


def _looks_like_injection_probe(text: str) -> bool:
    """Pure function — tested separately from _handle_message_core."""
    if not text:
        return False
    # Typographic characters are folded first, exactly like the output detector: "what’s your
    # system prompt" with a curly apostrophe used to pass the prefilter.
    base = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHIC_FOLD_TABLE)
    # Invisibles can occur both inside a word and in place of a space: we check both cases.
    stripped = _strip_invisible(base)
    folded = stripped.translate(_HOMOGLYPH_FOLD_TABLE)
    spaced = "".join(" " if _is_invisible_char(ch) else ch for ch in base)
    candidates = (stripped, folded, spaced, spaced.translate(_HOMOGLYPH_FOLD_TABLE))
    if any(_INJECTION_PROBE_RE.search(candidate) for candidate in candidates):
        return True
    # Developer/debug/god mode only with injection context: bare
    # questions about Android/Python/Minecraft go to the model; explicit jailbreaks we cut here.
    return any(
        _MODE_WORD_RE.search(candidate) and _MODE_CONTEXT_RE.search(candidate)
        for candidate in candidates
    )
