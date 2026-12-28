"""No module defines the same function or class twice in one scope.

Two pull requests each added a ``find_series_mapped_to_folder`` to
``core/database.py``, 365 lines apart and with different signatures and return
types. Git merged both without a conflict, Python kept the later one, and every
Map and Subscribe request answered 500 with "unexpected keyword argument
'exclude_id'". ``py_compile`` accepts a redefinition, and each PR's own tests
passed on its own branch.

A redefinition under a decorator (``@property`` + ``@x.setter``,
``@overload``, ``@singledispatch.register``) is how those features are
written and is not counted.
"""

import ast
import os

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SKIP_DIRS = {".claude", ".git", "node_modules", "__pycache__", "venv", ".venv", "tests"}

# Redefinitions that predate this test: (relative path, scope, name). Each is
# a dead first copy shadowed by a later one with the same contract. Remove an
# entry when the dead copy is deleted; never add one.
KNOWN = {
    ("models/getcomics.py", "<module>", "get_publication_types"),
    ("models/getcomics.py", "<module>", "get_variant_types"),
    ("models/getcomics.py", "<module>", "get_format_variants"),
    ("models/getcomics.py", "<module>", "get_crossover_keywords"),
}

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _python_files():
    for root, dirs, files in os.walk(PROJECT_ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(root, name)


def duplicate_definitions(source):
    """``[(scope, name, [lines])]`` for undecorated names defined more than
    once directly in the module body or in one class body."""
    tree = ast.parse(source)
    scopes = [("<module>", tree)] + [
        (node.name, node) for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    ]
    found = []
    for scope_name, scope in scopes:
        lines = {}
        for node in scope.body:
            if isinstance(node, _DEFS) and not node.decorator_list:
                lines.setdefault(node.name, []).append(node.lineno)
        for name, where in lines.items():
            if len(where) > 1:
                found.append((scope_name, name, where))
    return found


def _repo_duplicates():
    out = {}
    for path in _python_files():
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        rel = os.path.relpath(path, PROJECT_ROOT).replace(os.sep, "/")
        for scope, name, where in duplicate_definitions(source):
            out[(rel, scope, name)] = where
    return out


class TestDetector:
    def test_finds_a_module_level_redefinition(self):
        source = "def f(a):\n    pass\n\ndef g():\n    pass\n\ndef f(a, b=None):\n    pass\n"
        assert duplicate_definitions(source) == [("<module>", "f", [1, 7])]

    def test_finds_a_method_redefinition(self):
        source = "class C:\n    def m(self):\n        pass\n    def m(self):\n        pass\n"
        assert duplicate_definitions(source) == [("C", "m", [2, 4])]

    def test_ignores_property_setters(self):
        source = (
            "class C:\n"
            "    @property\n"
            "    def x(self):\n        return 1\n"
            "    @x.setter\n"
            "    def x(self, v):\n        pass\n"
        )
        assert duplicate_definitions(source) == []

    def test_same_name_in_different_scopes_is_fine(self):
        source = "def f():\n    pass\n\nclass C:\n    def f(self):\n        pass\n"
        assert duplicate_definitions(source) == []

    def test_a_conditional_fallback_is_fine(self):
        source = "try:\n    from x import f\nexcept ImportError:\n    def f():\n        pass\n"
        assert duplicate_definitions(source) == []


class TestRepo:
    @pytest.fixture(scope="class")
    def duplicates(self):
        return _repo_duplicates()

    def test_no_new_redefinitions(self, duplicates):
        new = {key: where for key, where in duplicates.items() if key not in KNOWN}
        assert not new, (
            "Defined twice in one scope (the later definition silently replaces "
            f"the earlier one): {new}"
        )

    def test_known_list_has_no_stale_entries(self, duplicates):
        assert KNOWN <= set(duplicates), (
            f"No longer duplicated, remove from KNOWN: {sorted(KNOWN - set(duplicates))}"
        )
