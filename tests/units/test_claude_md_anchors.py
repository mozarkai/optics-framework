"""CLAUDE.md `path:line` anchors must still point at the symbol they name."""
import ast
import pathlib
import re


ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "optics_framework"
_PAIR = re.compile(
    r"`@?(?P<symbol>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?:\([^`]*\))?`"
    r" \(`(?P<path>[\w./]+\.py)`"
)


def _anchor_pairs():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    for md_line, line in enumerate(text.splitlines(), 1):
        for match in _PAIR.finditer(line):
            yield md_line, match["symbol"], match["path"]


def _resolve(path: str) -> pathlib.Path | None:
    for candidate in (ROOT / path, PACKAGE / path):
        if candidate.is_file():
            return candidate
    matches = [p for p in PACKAGE.rglob("*.py") if p.as_posix().endswith("/" + path)]
    return matches[0] if len(matches) == 1 else None





class _DeclarationFinder(ast.NodeVisitor):
    def __init__(self, name: str):
        self.name = name
        self.found = False

    def visit_FunctionDef(self, node):
        if node.name == self.name:
            self.found = True

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        if node.name == self.name:
            self.found = True

    def visit_Import(self, node):
        for alias in node.names:
            if (alias.asname or alias.name.split(".")[0]) == self.name:
                self.found = True

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if (alias.asname or alias.name) == self.name:
                self.found = True

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == self.name:
                self.found = True
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if isinstance(node.target, ast.Name) and node.target.id == self.name:
            self.found = True
        self.generic_visit(node)


def _declares(statements, name: str) -> bool:
    finder = _DeclarationFinder(name)
    for statement in statements:
        finder.visit(statement)
    return finder.found


def _class_members(tree: ast.Module, name: str):
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and _declares(node.body, name)
    ]


def _symbol_exists(tree: ast.Module, symbol: str, module_name: str) -> bool:
    if symbol == module_name:
        return True

    parts = symbol.split(".")
    name = parts[-1]
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]

    if len(parts) == 1:
        return _declares(tree.body, name) or any(
            _declares(cls.body, name) for cls in classes
        )

    owner = parts[-2]

    if owner in {"self", "cls"}:
        return bool(_class_members(tree, name))

    matching_classes = [cls for cls in classes if cls.name == owner]
    if matching_classes:
        return any(_declares(cls.body, name) for cls in matching_classes)

    # Do not fall back to another class when the named owner exists.
    if any(cls.name == owner for cls in classes):
        return False

    if _declares(tree.body, name):
        return True

    # Object-qualified references such as session.optics.build:
    # accept a class member only when its name is unambiguous in this file.
    return len(_class_members(tree, name)) == 1


def test_claude_md_anchors_resolve_to_their_symbols():
    unresolved = []
    for md_line, symbol, path in _anchor_pairs():
        source = _resolve(path)
        if source is None:
            unresolved.append(
                f"CLAUDE.md:{md_line} {symbol} -> {path} (file not found)"
            )
            continue

        try:
            tree = ast.parse(source.read_text(encoding="utf-8"))
        except SyntaxError as error:
            unresolved.append(
                f"CLAUDE.md:{md_line} {symbol} -> {path} (syntax error: {error})"
            )
            continue

        if not _symbol_exists(tree, symbol, source.stem):
            unresolved.append(
                f"CLAUDE.md:{md_line} {symbol} -> {path} (symbol not found)"
            )

    assert not unresolved, (
        "Unresolved CLAUDE.md symbol anchors:\n" + "\n".join(unresolved)
    )


def test_qualified_symbols_resolve_to_the_named_class():
    source = """
class FirstRunner:
    def run(self):
        pass

class SecondRunner:
    def run(self):
        pass
"""
    tree = ast.parse(source)

    assert _symbol_exists(tree, "FirstRunner.run", "example")
    assert _symbol_exists(tree, "SecondRunner.run", "example")
    assert not _symbol_exists(tree, "ThirdRunner.run", "example")


def test_object_qualified_symbols_resolve_across_multiple_classes():
    source = """
class FirstRunner:
    def run(self):
        pass

class SecondRunner:
    def run(self):
        pass
"""
    tree = ast.parse(source)

    assert _symbol_exists(tree, "self.run", "example")
    assert not _symbol_exists(tree, "self.missing", "example")
