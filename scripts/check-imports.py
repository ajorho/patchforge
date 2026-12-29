#!/usr/bin/env python3
"""Static import checker for the PatchForge package.

Resolves every relative import in `app/` against the filesystem so wrong-depth
mistakes (`from . import audit` inside a subpackage) fail in a second instead of
at uvicorn boot. Run from anywhere:  python3 scripts/check-imports.py
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "server"
PKG = ROOT / "app"


def module_exists(base: Path, name: str) -> bool:
    """True if `name` is importable as base/name.py or base/name/__init__.py."""
    if (base / f"{name}.py").is_file():
        return True
    return (base / name / "__init__.py").is_file()


def package_of(path: Path) -> Path:
    """Directory that contains the module, i.e. where its siblings live."""
    return path.parent


def check_file(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        return [f"{path}: SyntaxError: {exc}"]

    rel = path.relative_to(PKG)
    pkg_dir = package_of(path)

    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level == 0:
            continue
        if node.level == 1:
            base = pkg_dir
        elif node.level == 2:
            base = pkg_dir.parent
        else:
            errors.append(f"{rel}:{node.lineno}: relative import level {node.level} unsupported")
            continue

        if not str(base).startswith(str(PKG)):
            errors.append(f"{rel}:{node.lineno}: import escapes the package ({base})")
            continue

        if node.module:
            # from ..foo import bar  -> foo must exist, bar must exist inside foo
            head = node.module.split(".")[0]
            if not module_exists(base, head):
                errors.append(
                    f"{rel}:{node.lineno}: no module '{head}' in {base.relative_to(ROOT)}"
                )
                continue
            inner = base / (head if (base / head).is_dir() else f"{head}.py")
            if inner.is_dir():
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    if not module_exists(inner, alias.name) and not _attr_in_module(inner, alias.name):
                        errors.append(
                            f"{rel}:{node.lineno}: '{alias.name}' not found in {inner.relative_to(ROOT)}"
                        )
        else:
            # from . import a, b
            for alias in node.names:
                if alias.name == "*":
                    continue
                if not module_exists(base, alias.name):
                    errors.append(
                        f"{rel}:{node.lineno}: '{alias.name}' is not a sibling module in {base.relative_to(ROOT)}"
                    )
    return errors


def _attr_in_module(pkg_dir: Path, name: str) -> bool:
    """Allow `from ..models import Host` — check the defining module exports it."""
    for candidate in pkg_dir.glob("*.py"):
        try:
            tree = ast.parse(candidate.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == name:
                    return True
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == name:
                        return True
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == name:
                    return True
    return False


def main() -> int:
    files = sorted(PKG.rglob("*.py"))
    errors: list[str] = []
    for f in files:
        errors.extend(check_file(f))
    if errors:
        print(f"FAIL — {len(errors)} unresolved import(s):")
        for e in errors:
            print(f"  {e}")
        return 1
    print(f"OK — {len(files)} modules, all relative imports resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
