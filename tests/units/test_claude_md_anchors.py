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
        self.function_depth = 0

    def visit_FunctionDef(self, node):
        if self.function_depth:
            return

        if node.name == self.name:
            self.found = True

        self.function_depth += 1
        try:
            for statement in node.body:
                self.visit(statement)
        finally:
            self.function_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        if self.function_depth:
            return
        if node.name == self.name:
            self.found = True

    def visit_Import(self, node):
        if self.function_depth:
            return
        for alias in node.names:
            if (alias.asname or alias.name.split(".")[0]) == self.name:
                self.found = True

    def visit_ImportFrom(self, node):
        if self.function_depth:
            return
        for alias in node.names:
            if (alias.asname or alias.name) == self.name:
                self.found = True

    def visit_Assign(self, node):
        for target in node.targets:
            if (
                not self.function_depth
                and isinstance(target, ast.Name)
                and target.id == self.name
            ):
                self.found = True
            elif (
                self.function_depth
                and isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in {"self", "cls"}
                and target.attr == self.name
            ):
                self.found = True
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        target = node.target
        if (
            not self.function_depth
            and isinstance(target, ast.Name)
            and target.id == self.name
        ):
            self.found = True
        elif (
            self.function_depth
            and isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id in {"self", "cls"}
            and target.attr == self.name
        ):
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
        if _declares(tree.body, name):
            return True
        return len(_class_members(tree, name)) == 1

    owner = parts[-2]

    if owner in {"self", "cls"}:
        return bool(_class_members(tree, name))

    matching_functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == owner
    ]
    if matching_functions:
        return any(_declares(function.body, name) for function in matching_functions)

    matching_classes = [cls for cls in classes if cls.name == owner]
    if matching_classes:
        return any(_declares(cls.body, name) for cls in matching_classes)

    # Class-style owners must resolve to an actual class in this file.
    # Ignore leading underscores when checking class-name capitalization.
    # Lowercase owners are treated as object-qualified references.
    if owner.lstrip("_")[0].isupper():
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



def test_unrelated_object_attributes_are_not_class_members():
    source = """
class FirstRunner:
    def configure(self, other):
        other.run = lambda: None
"""
    tree = ast.parse(source)

    assert not _symbol_exists(tree, "FirstRunner.run", "example")


def test_nested_function_is_not_treated_as_class_member():
    source = """
class FirstRunner:
    def configure(self):
        def run():
            pass
"""
    tree = ast.parse(source)

    assert not _symbol_exists(tree, "FirstRunner.run", "example")



def test_nested_function_in_control_flow_is_not_a_class_member():
    source = """
class FirstRunner:
    def configure(self):
        if True:
            def run():
                pass
"""
    tree = ast.parse(source)

    assert not _symbol_exists(tree, "FirstRunner.run", "example")

def test_function_local_assignment_is_not_a_module_symbol():
    source = """
def configure():
    run = lambda: None
"""
    tree = ast.parse(source)

    assert not _symbol_exists(tree, "run", "example")

def test_missing_class_owner_is_rejected_with_one_matching_member():
    tree = ast.parse("""
class FirstRunner:
    def run(self):
        pass
""")

    assert _symbol_exists(tree, "FirstRunner.run", "example")
    assert not _symbol_exists(tree, "ThirdRunner.run", "example")
    assert not _symbol_exists(tree, "_ThirdRunner.run", "example")


def test_private_class_qualified_reference_is_supported():
    tree = ast.parse("""
class _FirstRunner:
    def run(self):
        pass
""")

    assert _symbol_exists(tree, "_FirstRunner.run", "example")


def test_function_local_import_is_not_a_class_member():
    tree = ast.parse("""
class FirstRunner:
    def configure(self):
        from helpers import run
""")

    assert not _symbol_exists(tree, "FirstRunner.run", "example")


def test_function_local_class_is_not_a_class_member():
    tree = ast.parse("""
class FirstRunner:
    def configure(self):
        class run:
            pass
""")

    assert not _symbol_exists(tree, "FirstRunner.run", "example")
