"""B0.2: every hub name referenced by real code or real patch calls must resolve.

Scope-aware: a `bot` rebound as a parameter/local (aiogram Bot) is not the hub. String targets are
taken from actual patch/setattr call syntax, not from prose. Unresolvable pair = red.
"""
import ast
import glob
import importlib
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _shadowed_ids(fn_node):
    """local names of a function that shadow the module-global `bot`"""
    ids = set()
    a = fn_node.args
    for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
        if arg is not None and arg.arg == "bot":
            ids.add("bot")
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store) and sub.id == "bot":
            ids.add("bot")
    # NB: an in-function `import bot` rebinds to the HUB itself, so it is not a shadow.
    return ids


def _hub_attr_reads():
    names = set()

    def visit(node, shadowed):
        for child in ast.iter_child_nodes(node):
            child_shadow = shadowed
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and "bot" in _shadowed_ids(child):
                child_shadow = shadowed | {"bot"}
            elif isinstance(child, ast.ClassDef):
                child_shadow = shadowed
            if not child_shadow:
                if isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id == "bot":
                    names.add(child.attr)
                elif (isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "getattr"
                      and child.args and isinstance(child.args[0], ast.Name) and child.args[0].id == "bot"
                      and len(child.args) > 1 and isinstance(child.args[1], ast.Constant)
                      and isinstance(child.args[1].value, str)):
                    names.add(child.args[1].value)
            visit(child, child_shadow)

    # Only lumen modules: in bot.py the module-level `bot` is the aiogram Bot instance
    # (`bot: Bot | None = None`, bot.py:1409), not the hub.
    for path in sorted(glob.glob(os.path.join(ROOT, "lumen", "*.py"))):
        tree = ast.parse(io.open(path, encoding="utf-8").read())
        top = set()
        for stmt in tree.body:
            for tgt in (getattr(stmt, "targets", [])):
                if isinstance(tgt, ast.Name) and tgt.id == "bot":
                    top.add("bot")
        if "bot" in top:
            continue
        visit(tree, set())
    return names


def _patch_call_targets():
    names = set()
    for path in sorted(glob.glob(os.path.join(ROOT, "tests", "*.py"))):
        tree = ast.parse(io.open(path, encoding="utf-8", errors="replace").read())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            fname = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if fname == "patch" and node.args and isinstance(node.args[0], ast.Constant) \
               and isinstance(node.args[0].value, str) and node.args[0].value.startswith("bot."):
                tail = node.args[0].value[4:]
                if tail.isidentifier():
                    names.add(tail)
            if fname in ("setattr", "delattr", "patch.object") and node.args \
               and isinstance(node.args[0], ast.Name) and node.args[0].id == "bot" \
               and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) \
               and isinstance(node.args[1].value, str):
                # raising=False deliberately injects a fresh attribute; not a hub-resolution contract
                if any(k.arg == "raising" and getattr(k.value, "value", True) is False for k in node.keywords):
                    continue
                names.add(node.args[1].value)
    return names


def test_hub_attr_reads_resolve():
    bot = importlib.import_module("bot")
    missing = sorted(n for n in _hub_attr_reads() if not hasattr(bot, n))
    assert not missing, f"bot.<attr> unreadable in hub: {missing}"


def test_patch_call_targets_resolve():
    bot = importlib.import_module("bot")
    missing = sorted(n for n in _patch_call_targets() if not hasattr(bot, n))
    assert not missing, f"patch('bot.X') targets unreadable in hub: {missing}"
