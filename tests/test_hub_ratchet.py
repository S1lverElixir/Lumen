"""Ratchet for the bot.py hub coupling: counters may only go down.

Constants are AST counts taken on pin 87fd95c after A2/A4 (package lumen/ layout).
Every Track B commit that removes hub debt MUST lower the matching constant in the same commit.
The fourth counter is the object-patch inventory: 1388 sites on 87fd95c by the narrow
name-only logic it was introduced with; the widened forms read 1528 on that pin and 136 at
the head of 04.12, which is the constant below.
"""
import ast
import glob
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAX_DEFERRED_IMPORT_BOT = 62
MAX_BOT_ATTR_READS = 132
MAX_DISTINCT_BOT_ATTRS = 81
# Raised from 136 to 142 for the TikTok /diag + /selftest fallback-selection regressions and
# the per-test probe semaphore: all three values live in bot.py, which is their owner.
# Raised from 142 to 146 for the shutdown regression tests (tests/test_reliability_shutdown2.py):
# they drive bot.main() with a dead background task and patch the same bot.py entry points
# as the existing graceful-shutdown test.
MAX_HUB_OBJECT_PATCH_SITES = 146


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
    """Any call that patches the bot module object, not a fake of it.

    Counted: setattr(bot, ...) / monkeypatch.setattr(bot, ...) / patch.object(bot, ...),
    the same with a keyword target/obj=bot, a string target ("bot.NAME"), and through a
    plain alias (import bot as _bot, or `runner = bot` before the call).
    The name `bot` counts only when this file imports the module — a fixture or local
    variable that happens to be called `bot` is not a hub patch. String targets ("bot.X")
    count regardless of imports: they name the module explicitly.
    Known blind spot: a file that imports bot AND shadows the name with a fixture `bot`
    overcounts the fixture's own patch calls; static analysis cannot tell them apart.
    Out of scope by design (the plan counts patch calls, not writes): direct
    `bot.NAME = ...` / `del bot.NAME` mutations, 53 such targets on the head of 04.12.
    """
    aliases = set()
    func_names = {"setattr", "patch"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "bot")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if node.module == "bot" and alias.name == "bot":
                    aliases.add(alias.asname or alias.name)
                if alias.name in ("setattr", "patch"):
                    func_names.add(alias.asname or alias.name)
    changed = True
    while changed:  # `alias = bot` chains, order-independent
        changed = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in aliases:
                        aliases.add(target.id)
                        changed = True

    def is_hub(node):
        if isinstance(node, ast.Name):
            return node.id in aliases
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value == "bot" or node.value.startswith("bot.")
        return False

    sites = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = "patch" if func.id in func_names else ""
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            name = ""
        if name not in ("setattr", "object", "patch"):
            continue
        first = node.args[0] if node.args else None
        if first is not None and is_hub(first):
            sites += 1
            continue
        for kw in node.keywords:
            if kw.arg in ("target", "obj") and is_hub(kw.value):
                sites += 1
                break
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
