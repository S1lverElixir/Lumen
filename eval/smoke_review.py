"""Offline review of live smoke answers: correctness signals, style and search evidence.

Reads the JSON produced by the live smoke suite. No network, no keys.
Run: python eval/smoke_review.py [path-to-json]
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DEFAULT = Path.home() / "AppData/Local/Temp/lumen_smoke_suite.json"

PROVIDER_LEAK_RE = re.compile(
    r"\b(?:gemini|gemma|deepseek|glm|openai|anthropic|google|munito|tavily|brave|exa|gpt|llama|qwen)\b",
    re.IGNORECASE,
)
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
SERVICE_GLYPHS_RE = re.compile("[✓✻∴∵⋯⋰⋱]")
URL_RE = re.compile(r"https?://[^\s)\]]+")
SEARCH_CLAIM_RE = re.compile(r"\b(?:я наш[её]л|поиск|в выдаче|источник|согласно)\b", re.IGNORECASE)

PRODUCTS = {
    "хатор": "hator", "фифайн": "fifine", "асус": "asus", "леново": "lenovo",
    "айфон": "iphone", "самсунг": "samsung", "jbl": "jbl", "oppo": "oppo",
    "rtx": "rtx", "rx": "rx", "shure": "shure", "rode": "rode",
}
NO_SEARCH = ("привет", "как дела", "закат", "python и java", "ялтинской")


def classify(question: str) -> dict:
    low = question.lower()
    comparison = any(word in low for word in ("сравни", "или", "что лучше", "что брать"))
    product = [latin for cyr, latin in PRODUCTS.items() if cyr in low or latin in low]
    no_search = any(word in low for word in NO_SEARCH)
    return {
        "comparison": comparison,
        "products": product,
        "no_search": no_search,
        "fresh": any(word in low for word in ("сегодня", "завтра", "сейчас", "курс", "сколько стоит", "выиграл", "рассвет")),
    }


def review(item: dict) -> dict:
    q = item.get("q", "")
    a = item.get("answer", "") or ""
    meta = classify(q)
    urls = URL_RE.findall(a)
    return {
        "q": q,
        "len": len(a),
        "empty": not bool(a.strip()),
        "urls": len(urls),
        "sources": bool(urls),
        "emoji": len(EMOJI_RE.findall(SERVICE_GLYPHS_RE.sub("", a))),
        "provider_leak": any(
            match.group(0).lower() not in q.lower()
            for match in PROVIDER_LEAK_RE.finditer(a)
        ),
        "stop_leak": "Остановить" in a,
        "table": "|---" in a or "| ---" in a,
        "headings": a.count("\n## "),
        "both_objects": (
            len(meta["products"]) >= 2 and all(p.lower() in a.lower() for p in meta["products"])
        ) if meta["comparison"] and meta["products"] else None,
        "official": "hator.com" in a.lower() if "hator" in meta["products"] else None,
        "search_honesty": bool(SEARCH_CLAIM_RE.search(a)),
        "meta": meta,
    }


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    if not path.exists():
        print(f"no suite file: {path}")
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = [review(item) for item in data]
    flagged = 0
    for row in rows:
        issues = []
        if row["empty"]:
            issues.append("EMPTY")
        if row["provider_leak"]:
            issues.append("PROVIDER")
        if row["stop_leak"]:
            issues.append("STOP")
        if row["emoji"]:
            issues.append(f"EMOJI={row['emoji']}")
        if row["meta"]["fresh"] and not row["sources"]:
            issues.append("NO_SOURCES")
        if row["both_objects"] is False:
            issues.append("ONE_OBJECT")
        if row["official"] is False:
            issues.append("NO_OFFICIAL")
        flagged += int(bool(issues))
        print(f"{'!!' if issues else 'ok'} len={row['len']:<5} urls={row['urls']:<2} "
              f"{','.join(issues) or 'clean'}  «{row['q'][:58]}»")
    print(f"\n{len(rows) - flagged}/{len(rows)} without a blocking issue")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
