import csv
import json
import yaml
import re
import inspect
from abc import ABC, abstractmethod
from functools import lru_cache, partial
from typing import Any, Callable, Iterable, Optional, Dict, Set, List, Tuple, cast
from optics_framework.common.config_handler import load_project_yaml
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import (
    ApiData,
    ApiDefinition,
    DeviceStep,
    ExpectedResultDefinition,
    PopupRule,
    parse_popup_rules,
)
from optics_framework.common.runner.step_params import readable_signature, split_params_by_signature
from optics_framework.common.utils import STORE_AS_PATTERN, unescape_csv_value


# A quoted run is one token. Applied to the whole step, so a locator keeps the quotes inside
# it (`//button[@id="save"]`) while a value written as one (`text="a b"`) gives them up.
_TOKEN = re.compile(r'''(?:[^\s"']|"[^"]*"|'[^']*')+''')
_WRAPPED = re.compile(r'''^(?P<q>["'])(?P<body>.*)(?P=q)$''', re.S)


def column_key(header: str) -> str:
    """A CSV header as every reader keys it: lower-cased, with each run of spaces, hyphens and underscores as one
    underscore, so `Element ID`, `element-id` and `Element_ID` name one column."""
    return re.sub(r"[\s_-]+", "_", header.strip().lower())


class CsvRow(dict):
    """A CSV row keyed by column, with its number as a spreadsheet shows it (the header is row 1)."""

    def __init__(self, cells: dict, number: int):
        super().__init__(cells)
        self.number = number


def is_element_id_column(header: str) -> bool:
    """Whether a CSV header names a locator column of an elements file: Element_ID, Element_ID_xpath, ..."""
    return column_key(header).startswith("element_id")


def is_elements_header(headers: Set[str]) -> bool:
    """Whether CSV headers are those of an elements file: Element_Name and at least one Element_ID* column."""
    return "element_name" in {column_key(h) for h in headers} and any(map(is_element_id_column, headers))


def _element_ids(row: dict) -> list[str]:
    """The non-empty locators of an elements row, in column order."""
    values = (str(value).strip() for key, value in row.items() if key is not None and is_element_id_column(key) and value)
    return [unescape_csv_value(value) for value in values if value]


def named_locators(rows: list[CsvRow]) -> dict[str, list[str]]:
    """Each element name of an elements file with its locators in column order; a name with none keeps an empty list."""
    elements: dict[str, list[str]] = {}
    for row in rows:
        name = row.get("element_name", "").strip()
        if name:
            elements.setdefault(name, []).extend(_element_ids(row))
    return elements


def _unbalanced_quote(step: str) -> bool:
    """Whether the token pattern would skip a non-whitespace character, which only an
    unpaired quote makes it do."""
    gap = 0
    for match in _TOKEN.finditer(step):
        if step[gap : match.start()].strip():
            return True
        gap = match.end()
    return bool(step[gap:].strip())


def _tokens(step: str) -> List[str]:
    """Whitespace-split, except that a quoted run holds together and a value written entirely
    in quotes is unwrapped — which is the only way a param can contain a space.

    Unwrapped whatever the value holds, not only when it holds a space: an editor writing
    every param as `name="value"` would otherwise hand the keyword the quotes as well, and
    `index="2"` would arrive as the string `"2"`.

    An unbalanced quote falls back to `.split()`: the pattern would drop the quote and split
    anyway, so `text=it's fine` keeps reading as it always has."""
    if _unbalanced_quote(step):
        return step.split()

    out = []
    for token in _TOKEN.findall(step):
        key, sep, value = token.partition("=")
        if whole := _WRAPPED.match(token):
            out.append(whole["body"])
        elif sep and (found := _WRAPPED.match(value)):
            out.append(f"{key}={found['body']}")
        else:
            out.append(token)
    return out


def _keyword_slug(name: str) -> str:
    return "_".join(name.replace("_", " ").split()).lower()


# The SDK/Robot facade (optics.py) exposes two keyword names the runtime map does not:
# an alias of press_element and the session teardown. They still belong in the catalogue,
# so a suite using one reports the unknown keyword instead of dispatching the words after
# it to the shorter runtime keyword that shares their prefix. Their arity is written out
# because reflection only walks the api classes.
_FACADE_KEYWORD_SLUGS = {"press_element_with_index": 3, "quit": 0}


def _arity(method) -> Optional[int]:
    """How many params a keyword takes, or nothing when it takes any number."""
    signature = readable_signature(method)
    if signature is None:
        return None
    parameters = list(signature.parameters.values())

    count = 0
    for parameter in parameters:
        if parameter.name == "self":
            continue
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            return None
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            count += 1
    return count


def _class_keyword_entries(cls) -> Dict[str, Optional[int]]:
    """Every public callable a class exposes, against the number of params it takes."""
    entries: Dict[str, Optional[int]] = {}
    for attr in dir(cls):
        if attr.startswith("_"):
            continue
        method = getattr(cls, attr)
        if callable(method):
            entries[attr] = _arity(method)
    return entries


@lru_cache(maxsize=1)
def _keyword_catalogue() -> Dict[str, Optional[int]]:
    """Every keyword slug the runtime registers, against the number of params it takes."""
    from optics_framework.api.keywords import KEYWORD_SOURCES

    catalogue: Dict[str, Optional[int]] = {}
    for cls in KEYWORD_SOURCES:
        catalogue.update(_class_keyword_entries(cls))
    catalogue.update(_FACADE_KEYWORD_SLUGS)
    return catalogue


def _keyword_names() -> frozenset:
    return frozenset(_keyword_catalogue())


def _matched_module_name(step: str, module_names: Set[str]) -> Optional[str]:
    if step in module_names:
        return step
    step_slug = _keyword_slug(step)
    for name in sorted(module_names, key=str):
        name = str(name)
        if "${" not in name and _keyword_slug(name) == step_slug:
            return name
    return None


def _split_at_variable(step: str) -> Optional[Tuple[str, List[str]]]:
    """The legacy split, for a step the catalogue cannot claim: the keyword is everything
    before the first token holding a `${...}`.

    Split on the token and not on the `${` itself, or `Press Element text=Login
    timeout=${t}` is cut through the middle and `text=Login timeout=` is read as part of
    the keyword name. Params are left exactly as `_tokens` returned them, so a quoted
    value keeps the spaces it was quoted for."""
    words = _tokens(step)
    for index, word in enumerate(words):
        if "${" in word:
            return " ".join(words[:index]), words[index:]
    return None


# A word that could be part of a keyword's name: letters, and nothing else. A param that
# is a number, a `${...}`, a `name=value`, a quoted value or a locator is none of these.
_NAME_WORD = re.compile(r"^[A-Za-z][A-Za-z_]*$")


def _mistyped(name: str, params: List[str]) -> bool:
    """Whether a catalogue match is really the front half of a misspelt longer keyword.

    `Swipe By Percent ${x} ${y}` matches `swipe`, leaving `By` and `Percent` as params —
    which the runner would then dispatch, silently doing the wrong thing instead of
    reporting an unknown keyword. Two exact signals, no fuzzy matching, and both need the
    next param to be a bare word: the word continues a name the catalogue knows
    (`swipe by` -> `swipe by percentage`), or the match cannot hold this many params
    (`Scroll To Element foo` gives `scroll` three, and it takes two).

    A keyword whose first param really is a bare word is unaffected: nothing extends
    `press element login`, and `press element` takes ten params."""
    if not params or not _NAME_WORD.match(params[0]):
        return False

    catalogue = _keyword_catalogue()
    extended = _keyword_slug(f"{name} {params[0]}") + "_"
    if any(slug.startswith(extended) for slug in catalogue):
        return True

    limit = catalogue.get(_keyword_slug(name))
    return limit is not None and len(params) > limit


def _catalogue_match(step: str) -> Optional[Tuple[str, List[str]]]:
    words = _tokens(step)
    catalogue = _keyword_names()
    for count in range(len(words), 0, -1):
        name = " ".join(words[:count])
        if _keyword_slug(name) in catalogue:
            return name, words[count:]
    return None


def parse_module_step(step: str, module_names: Optional[Set[str]] = None) -> Tuple[str, List[str]]:
    """Split a YAML module step into its keyword, or a module named in ``module_names``, and its params."""
    step = step.strip()
    if not step:
        return "", []

    if module_names:
        matched = _matched_module_name(step, module_names)
        if matched is not None:
            return matched, []

    # The catalogue answers first, or a keyword whose first param is a plain value has
    # nothing to split on and `Sleep 5` reads as a keyword named `sleep 5`.
    match = _catalogue_match(step)
    if match is not None and not _mistyped(*match):
        return match

    split = _split_at_variable(step)
    if split is not None:
        return split

    return step, []


class DataReader(ABC):
    """Abstract base class for reading data from various file formats."""

    @abstractmethod
    def read_file(self, file_path: str) -> list | dict:
        """
        Read a file and return its contents as a list of dictionaries (CSV) or a dictionary (YAML).

        :param file_path: Path to the file.
        :type file_path: str
        :return: A list of dictionaries (CSV) or a dictionary (YAML) representing the file contents.
        :rtype: Union[list, dict]
        """
        pass

    @abstractmethod
    def read_test_cases(self, file_path: str) -> dict:
        """
        Read a file containing test cases and return a dictionary mapping
        each test case to its list of test steps.

        :param file_path: Path to the file.
        :type file_path: str
        :return: A dictionary where keys are test case names and values are lists of test steps.
        :rtype: dict
        """
        pass

    @abstractmethod
    def read_modules(
        self, file_path: str, module_names: Optional[Set[str]] = None
    ) -> dict:
        """
        Read a file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        :param file_path: Path to the file.
        :type file_path: str
        :param module_names: Every module name in the project, for a reader that has to tell a
            module reference from a keyword. A suite is split across files, so a name defined
            in one file may be referenced from another.
        :return: A dictionary where keys are module names and values are lists of (module_step, params) tuples.
        :rtype: dict
        """
        pass

    def read_module_names(self, file_path: str) -> Set[str]:
        """The module names a file defines, so a caller can gather the project-wide set before
        any step is parsed. The names are the dictionary's keys, which no step parsing affects.

        :param file_path: Path to the file.
        :return: The module names defined in that file.
        """
        return set(self.read_modules(file_path))

    @abstractmethod
    def read_elements(self, file_path: Optional[str]) -> dict:
        """
        Read a file containing element information and return a dictionary mapping
        element names to their corresponding element IDs.

        :param file_path: Path to the file, or None if elements are not provided.
        :type file_path: Optional[str]
        :return: A dictionary where keys are element names and values are element IDs.
        :rtype: dict
        """
        pass


def _continuation(column: str, taken: set[str]) -> str:
    """The first name not in ``taken`` for a cell that continues ``column``: ``param_2`` continues as ``param_3``,
    a column with no number as ``name#1``."""
    stem = column.rstrip("0123456789")
    digits = column[len(stem):]
    n = 0
    while True:
        n += 1
        name = f"{stem}{int(digits) + n}" if digits else f"{column}#{n}"
        if name not in taken:
            return name


def _header_keys(written: list[str], source: str) -> list[str]:
    """The ``column_key`` of each header cell. A padded header's empty cells at the end are dropped, so the cells
    under them read as cells past the header; an empty cell between two named ones continues the named column to
    its left. Two headers with one key are refused: one column's cells would silently replace the other's."""
    while written and not written[-1].strip():
        written = written[:-1]
    keys = [column_key(h) for h in written]
    first: dict[str, int] = {}
    for index, key in enumerate(keys):
        if key in first:
            earlier = first[key]
            raise OpticsError(Code.E0503, message=(
                f'{source} has two columns named "{written[earlier].strip()}" and "{written[index].strip()}" '
                f"(columns {earlier + 1} and {index + 1}), which read as one. Rename or remove one of them."
            ))
        if key:
            first[key] = index
    taken = set(keys)
    left = ""
    for index, key in enumerate(keys):
        if key:
            left = key
        elif left:
            keys[index] = _continuation(left, taken)
            taken.add(keys[index])
    return keys


def csv_columns(lines: Iterable[str], source: str) -> list[str]:
    """The columns of the CSV text ``source`` holds, in header order, keyed as ``csv_rows`` keys a row's cells."""
    return _header_keys(next(csv.reader(lines), []), source)


def csv_rows(lines: Iterable[str], source: str) -> list[CsvRow]:
    """The rows of the CSV text ``source`` holds, keyed by ``_header_keys``, with a short row's missing cells empty
    and cells past the header continuing its last column."""
    reader = csv.reader(lines)
    header = _header_keys(next(reader, []), source)
    rows = []
    for number, cells in enumerate(reader, 2):
        if not cells:
            continue
        names, taken = list(header), set(header)
        while len(names) < len(cells):
            names.append(_continuation(header[-1] if header else "", taken))
            taken.add(names[-1])
        rows.append(CsvRow({name: cells[i] if i < len(cells) else "" for i, name in enumerate(names)}, number))
    return rows


_STEP = re.compile(r"test_step(?:[_#]?\d+)?")


def is_step_column(key: str) -> bool:
    """Whether a test_cases column holds steps: test_step, a test_step_<n> column or a cell past the header."""
    return bool(_STEP.fullmatch(key))


def test_steps(row: dict) -> list[str]:
    """The non-empty steps of a test_cases row: the cells of its step columns, in column order."""
    return [step for key, cell in row.items() if is_step_column(key) and (step := cell.strip())]


def named_entries(section: object) -> list[tuple[str, object]]:
    """The (name, value) pairs of a YAML section written as one mapping or as a list of one-key mappings."""
    items = [section] if isinstance(section, dict) else section
    if not isinstance(items, list):
        return []
    return [entry for item in items if isinstance(item, dict) for entry in item.items()]


# The project sections a YAML file can hold, by the key's words in lower case.
_YAML_SECTIONS = {"test cases": "test_cases", "testcases": "test_cases", "modules": "modules", "elements": "elements"}


def yaml_section_name(key: object) -> Optional[str]:
    """The section a YAML key names (``test_cases``, ``modules`` or ``elements``), or None.

    Case is ignored and ``_`` or ``-`` reads as a space, so ``Test Cases``, ``test_cases``
    and ``TEST-CASES`` all name the test cases. ``find_files`` sorts files with this and the
    reader reads with it, so a file is never sorted by one key and read by another.
    """
    words = str(key).replace("_", " ").replace("-", " ").split()
    return _YAML_SECTIONS.get(" ".join(words).casefold())


def yaml_section(data: object, section: str) -> list[tuple[str, object]]:
    """The (name, value) entries of one section of a YAML file, from every key that names it, in file order."""
    if not isinstance(data, dict):
        return []
    return [
        entry
        for key, value in data.items()
        if yaml_section_name(key) == section
        for entry in named_entries(value)
    ]


def yaml_items(written: object) -> list:
    """What a YAML test case or module holds, written as a list or as one string."""
    items = [written] if isinstance(written, str) else written
    return [item for item in items if item is not None] if isinstance(items, list) else []


def yaml_steps(written: object) -> list[str]:
    """A YAML module's steps, written as a list or as one string; empty items are dropped."""
    return [step for item in yaml_items(written) if (step := str(item).strip())]


_PARAM = re.compile(r"param(_.*|\d+)|module_step#\d+")


def param_columns(columns: Iterable[str]) -> list[str]:
    """The columns a modules row's params are read from, in column order: the param_* and param<n> columns and the
    cells past the header that continue module_step."""
    return [key for key in columns if _PARAM.fullmatch(key)]


def modules_from_rows(rows: list[CsvRow], source: str) -> dict:
    """Module name to its (module_step, params) steps, from ``module_name,module_step,param_n`` rows of ``source``.
    Params are the param_* and param<n> columns and the cells past the header that continue module_step or a
    param column, in column order, placed by ``_params_of_cells``.

    A row that has a step but no module name, or params but no step, is refused: dropping it
    would leave out a step the user wrote, and the run would pass without it."""
    modules: dict = {}
    for row in rows:
        name, step = row.get("module_name", "").strip(), row.get("module_step", "").strip()
        cells = [unescape_csv_value(row[key].strip()) for key in param_columns(row)]
        if not step and any(cells):
            raise OpticsError(Code.E0503, message=(
                f"{source} row {row.number} has params but no module_step. "
                "Put the keyword or module it runs in its module_step cell."
            ))
        if step and not name:
            raise OpticsError(Code.E0503, message=(
                f'{source} row {row.number} has a step but no module_name (step: "{step}"). '
                "Write the module's name in that row: a name does not carry over from the row above."
            ))
        if name and step:
            modules.setdefault(name, []).append((step, _params_of_cells(step, cells)))
        elif name:
            internal_logger.warning(f"{source} row {row.number} names the module {name} but has no step; it is skipped.")
    return modules


def _keyword_method(step: str) -> Optional[Callable]:
    """The keyword a step names, as a session holds it, for reading its params; nothing for a module."""
    from optics_framework.api.keywords import KEYWORD_SOURCES

    slug = _keyword_slug(step)
    method = next((getattr(cls, slug) for cls in KEYWORD_SOURCES if callable(getattr(cls, slug, None))), None)
    return partial(method, None) if method else None


def _params_of_cells(step: str, cells: List[str]) -> List[str]:
    """A step's params from its ``param_n`` cells.

    An empty cell gives its param no value, so the keyword's default applies, as it does to a cell
    left off the end. The cells after it are written by name (``index=2``): dropping the empty cell
    alone would move each of them one param to the left. Where a cell has no param of its own to
    name, the empty cells are only dropped, as they always were: before the first value, in a step
    that is not a keyword, and in a row with a cell past the keyword's last named param (``*args``).
    """
    filled = [cell for cell in cells if cell]
    cells = cells[cells.index(filled[0]):] if filled else []
    if cells[: len(filled)] == filled:
        return filled
    method = _keyword_method(step)
    if method is None:
        return filled
    store_as = [cell for cell in cells if STORE_AS_PATTERN.match(cell)]
    positional, named = split_params_by_signature(method, [cell for cell in cells if cell not in store_as])
    names = [p.name for p in inspect.signature(method).parameters.values() if p.kind is p.POSITIONAL_OR_KEYWORD]
    params = _place_cells(positional, names, named)
    if params is None:
        return filled
    return params + [f"{key}={value}" for key, value in named.items()] + store_as


def _place_cells(positional: List[str], names: List[str], named: Dict[str, str]) -> Optional[List[str]]:
    """The positional cells, each written by name once an empty cell came before it; ``None`` when a cell has no param."""
    params: List[str] = []
    place, after_empty = 0, False
    for cell in positional:
        if not cell:
            after_empty = True
            place += 1
            continue
        # A param the row also writes by name is that cell's, so this one takes the next.
        while after_empty and names[place:] and names[place] in named:
            place += 1
        if place >= len(names):
            return None
        params.append(f"{names[place]}={cell}" if after_empty else cell)
        place += 1
    return params


def elements_from_rows(rows: list[CsvRow], source: str) -> dict:
    """Element name to its locators, in fallback order, from ``Element_Name,Element_ID`` rows of ``source``.
    A row with a locator but no name is refused, since its locator would be dropped."""
    for row in rows:
        if _element_ids(row) and not row.get("element_name", "").strip():
            raise OpticsError(Code.E0503, message=(
                f"{source} row {row.number} holds a locator but no Element_Name. "
                "Write the element's name in that row: a name does not carry over from the row above."
            ))
    return {name: ids for name, ids in named_locators(rows).items() if ids}


class CSVDataReader(DataReader):
    """Concrete implementation of DataReader for CSV files."""

    def read_file(self, file_path: str) -> list[CsvRow]:
        """
        Read a CSV file and return its rows, keyed as ``csv_rows`` keys them.

        :param file_path: Path to the CSV file.
        :type file_path: str
        :return: The CSV rows.
        :rtype: list[CsvRow]
        """
        with open(file_path, "r", encoding="utf-8-sig") as f:
            return csv_rows(f, file_path)

    def read_test_cases(self, file_path: str) -> dict:
        """
        Read a CSV file containing test cases and return a dictionary mapping
        each test case to its list of test steps.

        :param file_path: Path to the test_cases CSV file.
        :type file_path: str
        :return: A dictionary where keys are test case names and values are lists of test steps.
        :rtype: dict
        """
        test_cases: dict = {}
        for row in self.read_file(file_path):
            test_case = row.get("test_case", "").strip()
            steps = test_steps(row)
            if steps and not test_case:
                raise OpticsError(Code.E0503, message=(
                    f'{file_path} row {row.number} has steps but no test_case (first step: "{steps[0]}"). '
                    "Write the test case's name in that row: a name does not carry over from the row above."
                ))
            if test_case and steps:
                device = row.get("device", "").strip()
                test_cases.setdefault(test_case, []).extend(DeviceStep(step, device) if device else step for step in steps)
        return test_cases

    def read_modules(
        self, file_path: str, module_names: Optional[Set[str]] = None
    ) -> dict:
        """
        Read a CSV file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        :param file_path: Path to the modules CSV file.
        :type file_path: str
        :param module_names: Unused — a CSV keeps each param in its own column, so the keyword
            name never has to be told from a module reference.
        :return: A dictionary where keys are module names and values are lists of (module_step, params) tuples.
        :rtype: dict
        """
        return modules_from_rows(self.read_file(file_path), file_path)

    def read_module_names(self, file_path: str) -> Set[str]:
        """Read only the module_name column, so the project-wide names pass neither parses
        steps nor repeats the malformed-row warnings the parse pass emits."""
        return {
            row["module_name"].strip()
            for row in self.read_file(file_path)
            if row.get("module_name") and str(row["module_name"]).strip()
        }

    def read_elements(self, file_path: Optional[str]) -> dict:
        """
        Read a CSV file containing element information and return a dictionary mapping
        element names to a list of their corresponding element IDs (for fallback support).

        :param file_path: Path to the elements CSV file, or None if not provided.
        :type file_path: Optional[str]
        :return: A dictionary where keys are element names and values are lists of element IDs.
        :rtype: Dict[str, List[str]]
        """
        if not file_path:
            return {}
        return elements_from_rows(self.read_file(file_path), file_path)

    def read_error_definitions(self, file_path: str) -> dict:
        """Read error_code, match_string, description, severity columns from a CSV file.

        ``match_string`` is matched as a case-insensitive substring against
        on-screen text (not a regex).
        """
        result = {}
        rows = self.read_file(file_path)
        for row in rows:
            code = row.get("error_code", "").strip()
            match_string = row.get("match_string", "").strip()
            if code and match_string:
                result[code] = {
                    "match_string": match_string,
                    "description": row.get("description", "").strip(),
                    "severity": row.get("severity", "").strip(),
                }
        return result


def _test_case_step(step: Any, where: str) -> str:
    """A YAML test case step: a module name, or one ``module: device`` pair."""
    if not isinstance(step, (dict, list)):
        return str(step).strip()
    if isinstance(step, dict) and len(step) == 1:
        module, device = next(iter(step.items()))
        if isinstance(module, str) and module.strip():
            if isinstance(device, str) and device.strip():
                return DeviceStep(module.strip(), device.strip())
            if isinstance(device, int) and not isinstance(device, bool):
                raise OpticsError(
                    Code.E0503,
                    message=f"{where} has the step {step!r}: put the device in quotes, or YAML does not read it as text.",
                )
    raise OpticsError(
        Code.E0503, message=f"{where} has the step {step!r}, which is not a module name or one 'module: device' pair.")


class YAMLDataReader(DataReader):
    """Concrete implementation of DataReader for YAML files."""

    def read_file(self, file_path: str) -> dict:
        """
        Read a YAML file and return its contents as a dictionary.

        :param file_path: Path to the YAML file.
        :type file_path: str
        :return: A dictionary representing the YAML content.
        :rtype: dict
        """
        try:
            return load_project_yaml(file_path) or {}
        except yaml.YAMLError as e:
            internal_logger.error(f"Error parsing YAML file {file_path}: {e}")
            return {}

    def read_test_cases(self, file_path: str) -> dict:
        """
        Read a YAML file containing test cases and return a dictionary mapping
        each test case to its list of test steps.

        :param file_path: Path to the YAML file.
        :type file_path: str
        :return: A dictionary where keys are test case names and values are lists of test steps.
        :rtype: dict
        """
        test_cases = {}
        for name, written in yaml_section(self.read_file(file_path), "test_cases"):
            name = str(name).strip()
            named = (_test_case_step(step, f"{file_path}: test case '{name}'") for step in yaml_items(written))
            steps = [step for step in named if step]
            if name and steps:
                test_cases[name] = steps
        return test_cases

    def _process_module_steps(
        self, steps: List[str], module_names: Optional[Set[str]] = None
    ) -> List[Tuple[str, List[str]]]:
        """
        Process a list of module steps into a list of (keyword, params) tuples.

        :param steps: List of step strings.
        :param module_names: Names defined in the same file, passed through to the step parser.
        :return: List of (keyword, params) tuples.
        """
        module_steps = []
        for step in steps:
            keyword, params = parse_module_step(step, module_names)
            if keyword:
                module_steps.append((keyword, params))
        return module_steps

    def read_modules(
        self, file_path: str, module_names: Optional[Set[str]] = None
    ) -> Dict[str, List[Tuple[str, List[str]]]]:
        """
        Read a YAML file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        :param file_path: Path to the YAML file.
        :type file_path: str
        :param module_names: Every module name in the project. Without it only this file's own
            names are known, and a step referencing a keyword-shaped module defined in another
            file — ``Sleep Well`` — would be read as the keyword ``Sleep``.
        :return: A dictionary where keys are module names and values are lists of (module_step, params) tuples.
        :rtype: dict
        """
        entries = yaml_section(self.read_file(file_path), "modules")
        # This file's own names as well, gathered before any step is parsed: a step may
        # reference a module defined below it.
        known_modules = set(module_names or ()) | {str(name).strip() for name, _ in entries if str(name).strip()}
        modules = {}
        for name, written in entries:
            name, steps = str(name).strip(), yaml_steps(written)
            if not name or not steps:
                internal_logger.warning(f"Warning: Module '{name}' is empty or invalid")
                continue
            modules[name] = self._process_module_steps(steps, known_modules)
        return modules

    def read_module_names(self, file_path: str) -> Set[str]:
        """Read only the module keys, so the project-wide names pass does not parse, and
        warn about, every step that the parse pass reads again."""
        entries = yaml_section(self.read_file(file_path), "modules")
        return {str(name).strip() for name, _ in entries if str(name).strip()}

    def read_elements(self, file_path: Optional[str]) -> dict:
        """
        Read a YAML file containing element information and return a dictionary mapping
        element names to a list of their corresponding element IDs (for fallback support).

        :param file_path: Path to the YAML file, or None if not provided.
        :type file_path: Optional[str]
        :return: A dictionary where keys are element names and values are lists of element IDs.
        :rtype: Dict[str, List[str]]
        """
        if not file_path:
            return {}
        elements = {}
        for name, value in yaml_section(self.read_file(file_path), "elements"):
            name = str(name).strip()
            # Support both single value and list of values for fallback
            if isinstance(value, list):
                values = [str(v).strip() for v in value if str(v).strip()]
            elif value is not None:
                values = [str(value).strip()] if str(value).strip() else []
            else:
                values = []
            if name and values:
                elements[name] = values
        return elements

    def read_api_data(self, file_path: str, existing_api_data: Optional[ApiData] = None) -> ApiData:
        """
        Reads a YAML file containing API definitions and merges it with existing ApiData.

        :param file_path: Path to the YAML file.
        :type file_path: str
        :param existing_api_data: Optional existing ApiData object to merge into.
        :type existing_api_data: Optional[ApiData]
        :return: An ApiData object representing the merged API definitions.
        :rtype: ApiData
        """
        data = self.read_file(file_path)
        api_data_content = data.get("api", data)
        try:
            new_api_data = ApiData(**api_data_content)
            internal_logger.debug(
                f"YAMLDataReader: New API data parsed: {new_api_data.model_dump_json(indent=2)}"
            )
            if existing_api_data:
                internal_logger.debug(
                    f"YAMLDataReader: Existing API data before merge: {existing_api_data.model_dump_json(indent=2)}"
                )
                self._merge_global_defaults(existing_api_data, new_api_data)
                self._merge_collections(existing_api_data, new_api_data)
                internal_logger.debug(
                    f"YAMLDataReader: Existing API data after merge: {existing_api_data.model_dump_json(indent=2)}"
                )
                return existing_api_data
            return new_api_data
        except Exception as e:
            internal_logger.error(f"Error parsing API data from {file_path}: {e}")
            raise ValueError(f"Invalid API data structure in {file_path}: {e}") from e

    def _merge_global_defaults(
        self, existing_api_data: ApiData, new_api_data: ApiData
    ) -> None:
        if new_api_data.global_defaults:
            if not isinstance(existing_api_data.global_defaults, dict):
                existing_api_data.global_defaults = {}
            existing_api_data.global_defaults.update(new_api_data.global_defaults)

    def _merge_collections(
        self, existing_api_data: ApiData, new_api_data: ApiData
    ) -> None:
        for collection_name, new_collection_obj in new_api_data.collections.items():
            if collection_name in existing_api_data.collections:
                existing_collection_obj = existing_api_data.collections[collection_name]
                self._merge_collection(existing_collection_obj, new_collection_obj)
            else:
                existing_api_data.collections[collection_name] = new_collection_obj

    def _merge_collection(self, existing_collection_obj, new_collection_obj) -> None:
        existing_collection_obj.global_headers.update(new_collection_obj.global_headers)
        for api_name, new_api_def in cast(
            Dict[str, ApiDefinition], new_collection_obj.apis
        ).items():
            if api_name in existing_collection_obj.apis:
                self._merge_api_def(existing_collection_obj.apis[api_name], new_api_def)
            else:
                existing_collection_obj.apis[api_name] = new_api_def

    def _merge_api_def(
        self, existing_api_def: ApiDefinition, new_api_def: ApiDefinition
    ) -> None:
        if new_api_def.expected_result and new_api_def.expected_result.extract:
            if existing_api_def.expected_result is None:
                existing_api_def.expected_result = ExpectedResultDefinition()
            if existing_api_def.expected_result.extract is None:
                existing_api_def.expected_result.extract = {}
            existing_api_def.expected_result.extract.update(
                new_api_def.expected_result.extract
            )


def merge_dicts(dict1: Dict, dict2: Dict, data_type: str) -> Dict:
    """
    Merge two dictionaries, logging warnings for duplicate keys.

    :param dict1: First dictionary.
    :param dict2: Second dictionary.
    :param data_type: Type of data (e.g., 'test_cases', 'modules', 'elements') for logging.
    :return: Merged dictionary.
    """
    merged = dict1.copy()
    for key, value in dict2.items():
        if key in merged:
            internal_logger.warning(
                f"Duplicate {data_type} key '{key}' found. Keeping value from second source.")
        merged[key] = value
    return merged


def read_popup_rules(file_path: str) -> List[PopupRule]:
    """Rules from a ``popup_rules.json`` file; a file that cannot be read stops the run with E0501."""
    try:
        with open(file_path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise OpticsError(Code.E0501, message=f"{file_path}: cannot read popup rules ({e})") from e
    return parse_popup_rules(raw, file_path)
