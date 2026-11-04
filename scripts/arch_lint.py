#!/usr/bin/env python3
"""Nuronixis architecture lint (S0.M4).

Enforces the four module-boundary rules (see `docs/runbooks/arch-lint.md`):

  1. No `db.query()` outside `app/modules/*/repositories/` or `app/bootstrap.py`.
  2. No cross-module `app.modules.<other>.repositories.*` imports — reads
     across module boundaries go through the other module's service.
  3. No `openai` / `meta_graph.*` SDK imports outside `app/integrations/`.
  5. File size: a file over 900 lines is a violation (split it by responsibility);
     files over 600 lines are listed as a warning by `--list`. `SIZE_ALLOWLIST` holds files that are
     over the limit today and are being split; it only ever shrinks.
  4. `app/main.py` only wires the app together — no business logic. Concretely:
     `main.py` may import `core.*`, `shared.*`, `integrations.*`,
     `modules.*.routers`, module `services.schedulers` files (currently
     `modules.bot.services.schedulers` and `modules.billing.services.schedulers`),
     and `app.bootstrap`. Any other `app.modules.*.services` /
     `app.modules.*.repositories` import in main.py is a violation.

Exit code:
  0 — no violations
  1 — one or more violations (printed to stderr)

Usage:
  python3 scripts/arch_lint.py           # exit 1 on any violation
  python3 scripts/arch_lint.py --list    # print all violations, exit 0
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent  # backend/
APP = ROOT / "app"


# ── File collection ──────────────────────────────────────────────────────

def iter_py_files() -> list[Path]:
    return [p for p in APP.rglob("*.py") if "__pycache__" not in p.parts]


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


# ── Rule 1: db.query only in repositories/ or bootstrap.py ───────────────

_QUERY_RE = re.compile(r"\b(?:db|session|db_session)\.query\s*\(")


def _strip_string_literals(source: str) -> str:
    """Blank out contents of every triple-quoted string and single-line string
    so pattern matches inside docstrings / regex literals don't count as code.
    Preserves line count so line numbers stay accurate."""
    out = []
    i = 0
    n = len(source)
    while i < n:
        # Triple-quoted strings (skip both raw and f- prefixes)
        if source[i:i+3] in ('"""', "'''"):
            quote = source[i:i+3]
            end = source.find(quote, i + 3)
            if end == -1:
                out.append(source[i:])
                break
            # Keep the newlines inside so line numbers align
            chunk = source[i:end + 3]
            out.append(quote + ("\n" * chunk.count("\n")) + quote)
            i = end + 3
            continue
        # Line comments — leave alone (we handle in caller)
        # Single-line strings
        if source[i] in ('"', "'"):
            quote = source[i]
            j = i + 1
            while j < n and source[j] != quote:
                if source[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if source[j] == "\n":
                    break
                j += 1
            out.append(quote + " " * (j - i - 1) + (quote if j < n and source[j] == quote else ""))
            i = j + 1 if j < n else j
            continue
        out.append(source[i])
        i += 1
    return "".join(out)


def check_db_query(path: Path) -> list[str]:
    rp = path.relative_to(APP)
    parts = rp.parts
    # Allow: bootstrap.py at app root, anything under app/bootstrap/ (post-S0.M4
    # split into a package), and anything under modules/*/repositories/
    if parts == ("bootstrap.py",):
        return []
    if len(parts) >= 1 and parts[0] == "bootstrap":
        return []
    if len(parts) >= 3 and parts[0] == "modules" and parts[2] == "repositories":
        return []
    source = _strip_string_literals(path.read_text())
    violations = []
    for i, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if _QUERY_RE.search(line):
            violations.append(f"{rel(path)}:{i}: `db.query(` outside a repository (rule 1)")
    return violations


# ── Rule 2: no cross-module .repositories. imports ───────────────────────

_MODULE_REPO_IMPORT_RE = re.compile(
    r"from\s+app\.modules\.([A-Za-z_]+)\.repositories(?:\.[A-Za-z_.]+)?\s+import"
)


def check_cross_module_repo(path: Path) -> list[str]:
    rp = path.relative_to(APP)
    parts = rp.parts
    if not (len(parts) >= 2 and parts[0] == "modules"):
        # Files outside modules/ shouldn't import module repos at all in
        # practice, but rule 2 is specifically about cross-module inside
        # modules/. Non-module files are covered by rule 4 (for main.py) or
        # convention (nothing else should reach in). Skip for rule 2.
        return []
    own_module = parts[1]
    violations = []
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        m = _MODULE_REPO_IMPORT_RE.search(line)
        if m and m.group(1) != own_module:
            violations.append(
                f"{rel(path)}:{i}: cross-module import from `modules.{m.group(1)}.repositories` "
                f"(own module: {own_module}) — go through {m.group(1)}'s service (rule 2)"
            )
    return violations


# ── Rule 3: openai / meta SDK only inside integrations/ ──────────────────

_OPENAI_RE = re.compile(r"^\s*(?:from\s+openai(?:\.|\s)|import\s+openai\b)")
_META_RE = re.compile(r"^\s*from\s+facebook_business\b|^\s*import\s+facebook_business\b")


def check_sdk_imports(path: Path) -> list[str]:
    rp = path.relative_to(APP)
    if rp.parts and rp.parts[0] == "integrations":
        return []
    violations = []
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        if _OPENAI_RE.match(line):
            violations.append(f"{rel(path)}:{i}: `openai` SDK import outside `integrations/` (rule 3)")
        if _META_RE.match(line):
            violations.append(f"{rel(path)}:{i}: `facebook_business` SDK import outside `integrations/` (rule 3)")
    return violations


# ── Rule 4: main.py wiring-only import allowlist ─────────────────────────

_ALLOWED_MAIN_IMPORT_PREFIXES = (
    "app.core.",
    "app.shared.",
    "app.integrations.",
    "app.bootstrap",
)
_MAIN_IMPORT_RE = re.compile(r"^\s*from\s+(app(?:\.[A-Za-z_]+)+)\s+import\s+(.+?)(?:\s*#.*)?$")


def check_main_wiring(path: Path) -> list[str]:
    if path.name != "main.py" or path.parent != APP:
        return []
    violations = []
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        m = _MAIN_IMPORT_RE.match(line)
        if not m:
            continue
        module = m.group(1)
        imported = m.group(2).strip()
        # Allow module routers (any modules.<X>.routers.*)
        if re.match(r"^app\.modules\.[A-Za-z_]+\.routers(?:\.|$)", module):
            continue
        # Allow module `services.schedulers` helpers — either as full dotted
        # import or as `from app.modules.<mod>.services import schedulers`.
        if re.fullmatch(r"app\.modules\.[A-Za-z_]+\.services\.schedulers", module):
            continue
        if re.fullmatch(r"app\.modules\.[A-Za-z_]+\.services", module) and re.fullmatch(
            r"schedulers(?:\s+as\s+\w+)?", imported
        ):
            continue
        # Allow explicit whitelist prefixes
        if any(module == p.rstrip(".") or module.startswith(p) for p in _ALLOWED_MAIN_IMPORT_PREFIXES):
            continue
        violations.append(
            f"{rel(path)}:{i}: main.py imports `{module}` — main.py may only import "
            f"routers, core/shared/integrations, bootstrap, or bot.schedulers (rule 4)"
        )
    return violations


# ── Rule 5: file size ────────────────────────────────────────────────────

SIZE_WARN_LINES = 600
SIZE_FAIL_LINES = 900
SIZE_ALLOWLIST = {
    "app/modules/bot/services/messenger/orchestrator.py",   # one 900-line function; to become a chain of stages
}


def check_file_size(path: Path) -> list[str]:
    name = rel(path)
    lines = len(path.read_text(encoding="utf-8").splitlines())
    if lines > SIZE_FAIL_LINES and name not in SIZE_ALLOWLIST:
        return [f"{name}: {lines} lines — over {SIZE_FAIL_LINES}; split it by responsibility (rule 5)"]
    return []


def size_warnings() -> list[str]:
    out = []
    for path in iter_py_files():
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > SIZE_WARN_LINES:
            out.append(f"{rel(path)}: {lines} lines")
    return sorted(out)


# ── Runner ───────────────────────────────────────────────────────────────

CHECKS = [
    ("Rule 1 — db.query outside repositories/",   check_db_query),
    ("Rule 2 — cross-module .repositories. import", check_cross_module_repo),
    ("Rule 3 — openai/meta SDK outside integrations/", check_sdk_imports),
    ("Rule 4 — main.py wiring-only",              check_main_wiring),
    ("Rule 5 — file size",                        check_file_size),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Nuronixis architecture lint")
    parser.add_argument("--list", action="store_true",
                        help="Print all violations but exit 0 (for reporting).")
    args = parser.parse_args()

    files = iter_py_files()
    all_violations: dict[str, list[str]] = {name: [] for name, _ in CHECKS}
    for path in files:
        for name, fn in CHECKS:
            all_violations[name].extend(fn(path))

    if args.list:
        warn = size_warnings()
        if warn:
            print(f"files over {SIZE_WARN_LINES} lines (warning):", *warn, sep="\n  ")
    total = sum(len(v) for v in all_violations.values())
    if total == 0:
        print("arch_lint: OK — 0 violations")
        return 0

    print(f"arch_lint: {total} violation(s) found\n", file=sys.stderr)
    for name, violations in all_violations.items():
        if not violations:
            continue
        print(f"── {name} ({len(violations)}) ──", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        print(file=sys.stderr)

    return 0 if args.list else 1


if __name__ == "__main__":
    sys.exit(main())
