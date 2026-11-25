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


# Names a module imports only so that other modules can import them from it (a deliberate re-export).
RE_EXPORTS = {
    ("app/integrations/arq_queue.py", "arq.Retry"),
    ("app/integrations/arq_queue.py", "arq.cron"),
    ("app/integrations/arq_queue.py", "arq.func"),
}


def test_no_unused_imports_in_app():
    problems = []
    for path in sorted(APP.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        name = str(path.relative_to(APP.parent))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for message in pyflakes_checker.Checker(tree, filename=name).messages:
            if isinstance(message, pyflakes_messages.UnusedImport) and (name, message.message_args[0]) not in RE_EXPORTS:
                problems.append(str(message))
    assert problems == [], "\n".join(problems)


def test_architecture_lint_is_clean():
    """Routers and services never query the database themselves, and modules only reach each other through services."""
    import subprocess
    import sys
    script = APP.parent / "scripts" / "arch_lint.py"
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, cwd=APP.parent)
    assert result.returncode == 0, result.stdout + result.stderr
