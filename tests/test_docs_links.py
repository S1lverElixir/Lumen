"""Documentation structure: relative links, image paths and anchors resolve, the docs index is complete, policy stays compact."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
IGNORED_DIRS = {".git", ".venv", ".qoder", "__pycache__", "node_modules", ".pytest_cache"}
SKIP_PREFIXES = ("http://", "https://", "mailto:", "data:")
LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
HTML_IMG_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.I)
FENCE_RE = re.compile(r"```.*?```", re.S)
CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


def _markdown_files():
    return sorted(
        path for path in REPO.rglob("*.md")
        if not IGNORED_DIRS.intersection(path.relative_to(REPO).parts)
    )


def _strip_code(text):
    return CODE_SPAN_RE.sub("", FENCE_RE.sub("", text))


def _slug(heading):
    text = heading.strip().lower()
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.replace("`", "").replace("*", "")
    text = re.sub(r"<[^>]+>", "", text)
    text = "".join(ch for ch in text if ch.isalnum() or ch in "-_ ")
    return text.replace(" ", "-")


def _anchors(path):
    seen = {}
    anchors = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = HEADING_RE.match(line)
        if not match:
            continue
        slug = _slug(match.group(1))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _target(path, link):
    target = link.split("#", 1)[0].split("?", 1)[0]
    return (path.parent / target).resolve() if target else path


def _check(path, link, anchor_cache, broken, check_anchor):
    if link.startswith(SKIP_PREFIXES):
        return
    target = _target(path, link)
    if not target.exists():
        broken.append(f"{path.relative_to(REPO)}: missing {link}")
        return
    if not check_anchor:
        return
    fragment = link.partition("#")[2]
    if fragment and target.suffix == ".md":
        if target not in anchor_cache:
            anchor_cache[target] = _anchors(target)
        if fragment not in anchor_cache[target]:
            broken.append(f"{path.relative_to(REPO)}: missing anchor {link}")


def test_relative_markdown_links_resolve():
    anchor_cache = {}
    broken = []
    for path in _markdown_files():
        text = _strip_code(path.read_text(encoding="utf-8"))
        for match in LINK_RE.finditer(text):
            _check(path, match.group(1), anchor_cache, broken, check_anchor=True)
        for match in IMAGE_RE.finditer(text):
            _check(path, match.group(1), anchor_cache, broken, check_anchor=False)
        for match in HTML_IMG_RE.finditer(text):
            _check(path, match.group(1), anchor_cache, broken, check_anchor=False)
    assert not broken, "\n".join(broken)


def test_docs_index_lists_every_living_document():
    docs = REPO / "docs"
    index = (docs / "README.md").read_text(encoding="utf-8")
    missing = [
        path.name for path in sorted(docs.glob("*.md"))
        if path.name != "README.md" and f"]({path.name})" not in index
    ]
    assert not missing, missing


def test_agents_policy_stays_compact():
    lines = (REPO / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) < 200, len(lines)


def test_readme_keeps_the_hugging_face_card_header():
    head = (REPO / "README.md").read_text(encoding="utf-8").splitlines()[:10]
    assert head[0] == "---"
    assert "sdk: docker" in head
