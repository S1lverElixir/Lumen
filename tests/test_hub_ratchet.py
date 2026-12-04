"""Ratchet for the bot.py hub coupling: counters may only go down.

Constants are AST counts taken on pin 87fd95c after A2/A4 (package lumen/ layout).
Every Track B commit that removes hub debt MUST lower the matching constant in the same commit.
The fourth counter is the object-patch inventory: 1388 sites on 87fd95c, 136 at e484f3c.
"""
import ast
import glob
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAX_DEFERRED_IMPORT_BOT = 62
MAX_BOT_ATTR_READS = 132
MAX_DISTINCT_BOT_ATTRS = 81
MAX_HUB_OBJECT_PATCH_SITES = 136


def _product_files():
    files = [os.path.join(ROOT, "bot.py")]
    files += sorted(glob.glob(os.path.join(ROOT, "lumen", "*.py")))
    return files


def _parse(path):
    with io.open(path, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def _deferred_import_bot(tree):
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If, ast.Try, ast.With)):
            body = list(getattr(node, "body", [])) + list(getattr(node, "orelse", []))
            body += [st for h in getattr(node, "handlers", []) for st in h.body]
            for stmt in body:
                if isinstance(stmt, ast.Import):
                    count += sum(1 for alias in stmt.names if alias.name == "bot")
    return count


def _bot_attr_uses(tree):
    names = set()
    reads = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "bot":
            names.add(node.attr)
            reads += 1
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "bot"
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            names.add(node.args[1].value)
            reads += 1
    return names, reads


def _test_files():
    return sorted(glob.glob(os.path.join(ROOT, "tests", "*.py")))


def _hub_object_patch_sites(tree):
    """monkeypatch.setattr(bot, ...) / patch.object(bot, ...): first arg bound to module bot."""
    aliases = {"bot"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "bot")
        elif isinstance(node, ast.ImportFrom) and node.module == "bot":
            aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "bot")
    sites = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else ""
        if name not in ("setattr", "object"):
            continue
        first = node.args[0]
        if isinstance(first, ast.Name) and first.id in aliases:
            sites += 1
    return sites


def test_hub_object_patch_sites_ratchet():
    total = 0
    for path in _test_files():
        total += _hub_object_patch_sites(_parse(path))
    assert total <= MAX_HUB_OBJECT_PATCH_SITES, (
        f"object patches on the hub grew: {total} > {MAX_HUB_OBJECT_PATCH_SITES}; patch the owner module instead"
    )


def test_deferred_import_bot_ratchet():
    total = sum(_deferred_import_bot(_parse(p)) for p in _product_files())
    assert total <= MAX_DEFERRED_IMPORT_BOT, (
        f"deferred `import bot` grew: {total} > {MAX_DEFERRED_IMPORT_BOT}; decouple instead of adding"
    )


def test_bot_attr_reads_ratchet():
    names = set()
    reads = 0
    for path in _product_files():
        n, r = _bot_attr_uses(_parse(path))
        names |= n
        reads += r
    assert reads <= MAX_BOT_ATTR_READS, f"bot.<attr> reads grew: {reads} > {MAX_BOT_ATTR_READS}"
    assert len(names) <= MAX_DISTINCT_BOT_ATTRS, f"distinct bot attrs grew: {len(names)} > {MAX_DISTINCT_BOT_ATTRS}"
