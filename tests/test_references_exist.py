"""Code that calls a function or sets a column that no longer exists fails only at run time, in the middle
of a customer's conversation (the AI context called a removed order lookup for two weeks; order creation
set a removed column). These checks read the source and catch both before a release."""
import ast
import importlib
import importlib.util
from pathlib import Path

from app import models

APP = Path(__file__).resolve().parent.parent / "app"


def _trees():
    for path in APP.rglob("*.py"):
        if "__pycache__" not in path.parts:
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def _module_aliases(path: Path, tree) -> dict:
    """{name used in this file: imported app module} for `from app.x import module` style imports."""
    pkg = ".".join(path.relative_to(APP.parent).with_suffix("").parts[:-1])
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                base = pkg.split(".")[:len(pkg.split(".")) - node.level + 1]
                mod = ".".join(base + ([mod] if mod else []))
            if not mod.startswith("app"):
                continue
            for a in node.names:
                full = f"{mod}.{a.name}"
                try:
                    if importlib.util.find_spec(full) is not None:
                        out[a.asname or a.name] = full
                except (ImportError, ValueError):
                    pass
        elif isinstance(node, ast.Import):
            out.update({a.asname: a.name for a in node.names if a.name.startswith("app") and a.asname})
    return out


def test_every_function_called_on_another_app_module_exists():
    """`order_lookup.latest_order_section` was called after it had been removed: every AI reply failed."""
    missing = []
    for path, tree in _trees():
        aliases = _module_aliases(path, tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                    and isinstance(node.value, ast.Name) and node.value.id in aliases):
                module = importlib.import_module(aliases[node.value.id])
                if not hasattr(module, node.attr):
                    missing.append(f"{path.relative_to(APP.parent)}:{node.lineno} {aliases[node.value.id]}.{node.attr}")
    assert not missing, missing


def test_order_rows_are_built_with_existing_columns():
    tables = {"OrderGroup": models.OrderGroup, "Order": models.Order, "OrderItem": models.OrderItem}
    wrong = []
    for path, tree in _trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "models"):
                continue
            model = tables.get(node.func.attr)
            if model is None:
                continue
            cols = set(model.__table__.columns.keys()) | set(model.__mapper__.relationships.keys())
            for kw in node.keywords:
                if kw.arg and kw.arg not in cols:
                    wrong.append(f"{path.relative_to(APP.parent)}:{node.lineno} {node.func.attr}({kw.arg}=)")
    assert not wrong, wrong
