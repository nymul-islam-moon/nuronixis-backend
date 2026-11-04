"""Guards that keep the code base clean: no undefined names anywhere in app/ (a missing function only shows
up when that code path runs, which is how a broken customer reply once reached develop)."""
import ast
from pathlib import Path

import pytest

pyflakes_checker = pytest.importorskip("pyflakes.checker")
pyflakes_messages = pytest.importorskip("pyflakes.messages")

APP = Path(__file__).resolve().parents[1] / "app"


def test_no_undefined_names_in_app():
    problems = []
    for path in sorted(APP.rglob("*.py")):
        name = str(path.relative_to(APP.parent))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for message in pyflakes_checker.Checker(tree, filename=name).messages:
            if isinstance(message, pyflakes_messages.UndefinedName):
                problems.append(str(message))
    assert problems == [], "\n".join(problems)
