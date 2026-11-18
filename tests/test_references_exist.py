"""Code that calls a function or sets a column that no longer exists fails only at run time, in the middle
of a customer's conversation (the AI context called a removed order lookup for two weeks; order creation
set a removed column). These checks read the source and catch both before a release."""
import ast
from pathlib import Path

from app import models
from app.modules.customers.services import order_lookup

APP = Path(__file__).resolve().parent.parent / "app"


def _trees():
    for path in APP.rglob("*.py"):
        if "__pycache__" not in path.parts:
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_every_order_lookup_function_called_exists():
    missing = []
    for path, tree in _trees():
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "order_lookup" and not hasattr(order_lookup, node.attr)):
                missing.append(f"{path.relative_to(APP.parent)}:{node.lineno} order_lookup.{node.attr}")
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
