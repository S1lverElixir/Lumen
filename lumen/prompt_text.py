"""Unicode-safe normalization and escaping for untrusted text in prompts."""
from __future__ import annotations

import unicodedata


def normalize_prompt_text(text: object, *, keep_newlines: bool = True) -> str:
    """Normalize width/quotes, strip invisible controls, and neutralize line separators."""
    base = unicodedata.normalize("NFKC", str(text or ""))
    out: list[str] = []
    for ch in base:
        if ch in "\u2028\u2029\u0085":
            out.append("\n" if keep_newlines else " ")
            continue
        if ch == "\u00a0":
            out.append(" ")
            continue
        category = unicodedata.category(ch)
        if category in ("Cf", "Cn", "Cs") or ch in ("\u115f", "\u1160", "\u2065", "\u2800", "\u3164", "\uffa0"):
            continue
        if category == "Cc":
            if ch == "\n" and keep_newlines:
                out.append("\n")
            elif ch in "\n\r\t\f\v":
                out.append(" ")
            continue
        out.append(ch)
    return "".join(out)


def escape_prompt_brackets(text: object, *, keep_newlines: bool = True) -> str:
    """Escape square brackets after normalization, including fullwidth lookalikes."""
    clean = normalize_prompt_text(text, keep_newlines=keep_newlines)
    return clean.replace("[", "(").replace("]", ")")
