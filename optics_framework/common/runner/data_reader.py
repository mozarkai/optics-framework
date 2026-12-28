import csv
import io
import json
import os
import yaml
import re
import inspect
import itertools
from abc import ABC, abstractmethod
from functools import lru_cache, partial
from typing import Any, Callable, Iterable, Iterator, Literal, NamedTuple, Optional, Dict, Set, List, Tuple
from optics_framework.common import api_schema
from optics_framework.common.config_handler import ANY_KEY, load_project_yaml
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import (
    ApiData,
    DeviceStep,
    PopupRule,
    parse_api_data,
    parse_popup_rules,
)
from optics_framework.common.runner.step_params import readable_signature, split_params_by_signature
from optics_framework.common.utils import STORE_AS_PATTERN, parse_json, unescape_csv_value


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
        """Read a file and return its contents as a list of dictionaries (CSV) or a dictionary (YAML)."""
        pass

    @abstractmethod
    def read_test_cases(self, file_path: str) -> dict:
        """Read a file containing test cases and return a dictionary mapping
        each test case to its list of test steps.
        """
        pass

    @abstractmethod
    def read_modules(
        self, file_path: str, module_names: Optional[Set[str]] = None
    ) -> dict:
        """Read a file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        ``module_names`` is every module name in the project, for readers that must tell
        a module reference from a keyword when a suite is split across files.
        """
        pass

    def read_module_names(self, file_path: str) -> Set[str]:
        """The module names a file defines, so a caller can gather the project-wide set before
        any step is parsed. The names are the dictionary's keys, which no step parsing affects.
        """
        return set(self.read_modules(file_path))

    @abstractmethod
    def read_elements(self, file_path: Optional[str]) -> dict:
        """Read a file containing element information and return a dictionary mapping
        element names to their corresponding element IDs.
        """
        pass


def _continuations(column: str, taken: set[str]) -> Iterator[str]:
    """The names, in order, of the cells that continue ``column``, each added to ``taken`` and none already in it:
    ``param_2`` continues as ``param_3``, ``param_4``, ..., a column with no number as ``name#1``, ``name#2``, ..."""
    stem = column.rstrip("0123456789")
    digits = column[len(stem):]
    for n in itertools.count(1):
        name = f"{stem}{int(digits) + n}" if digits else f"{column}#{n}"
        if name not in taken:
            taken.add(name)
            yield name


def column_keys(written: list[str], source: str = "<csv>") -> list[str]:
    """The ``column_key`` of each cell of a header row, as ``csv_rows`` keys a row's cells. A padded header's empty
    cells at the end are dropped, so the cells under them read as cells past the header; an empty cell between two
    named ones continues the named column to its left. Two headers with one key are refused: one column's cells
    would silently replace the other's."""
    keys = [column_key(h) for h in written]
    while keys and not keys[-1]:
        keys.pop()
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
    left: Iterator[str] | None = None
    for index, key in enumerate(keys):
        if key:
            left = _continuations(key, taken)
        elif left is not None:
            keys[index] = next(left)
    return keys


def csv_rows(lines: Iterable[str], source: str = "<csv>") -> list[CsvRow]:
    """The rows of the CSV text ``source`` holds, keyed by ``column_keys``, with a short row's missing cells empty
    and cells past the header continuing its last column."""
    reader = csv.reader(lines)
    header = column_keys(next(reader, []), source)
    names = list(header)
    more = _continuations(header[-1] if header else "", set(header))
    rows = []
    for number, cells in enumerate(reader, 2):
        if not cells:
            continue
        names.extend(itertools.islice(more, max(0, len(cells) - len(names))))
        width = max(len(header), len(cells))
        rows.append(CsvRow({name: cells[i] if i < len(cells) else "" for i, name in enumerate(names[:width])}, number))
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


SectionKind = Literal["test_cases", "modules", "elements", "api"]

# The keys a project YAML names each section by, as words in lower case. The file classifier and every
# reader take them from here, so a file is never sorted under a section whose reader skips it.
SECTION_KEYS: dict[SectionKind, frozenset[str]] = {
    "test_cases": frozenset({"test cases", "testcases"}),
    "modules": frozenset({"modules"}),
    "elements": frozenset({"elements"}),
    "api": frozenset({"api", "apis"}),
}


def yaml_section_name(key: object) -> Optional[SectionKind]:
    """The section a YAML key names (``test_cases``, ``modules``, ``elements`` or ``api``), or None.

    Case is ignored and ``_`` or ``-`` reads as a space, so ``Test Cases``, ``test_cases``
    and ``TEST-CASES`` all name the test cases. ``find_files`` sorts files with this and the
    reader reads with it, so a file is never sorted by one key and read by another.
    """
    words = " ".join(str(key).replace("_", " ").replace("-", " ").split()).casefold()
    return next((section for section, spellings in SECTION_KEYS.items() if words in spellings), None)


def _yaml_section_values(data: object, section: SectionKind) -> list[Any]:
    """What a YAML file holds under every key that names ``section``, in file order."""
    if not isinstance(data, dict):
        return []
    return [value for key, value in data.items() if yaml_section_name(key) == section]


def yaml_section(data: object, section: SectionKind, file_path: str) -> list[tuple[str, object]]:
    """The (name, value) entries of one section of a YAML file, from every key that names it, in file order."""
    return _named_once([entry for value in _yaml_section_values(data, section) for entry in named_entries(value)], section, file_path)


def _shaped(kind: SectionKind, value: object) -> bool:
    """Whether a value under a section's key holds that section: a mapping, no value, or for named entries a list
    with a mapping in it (the reader skips the other items)."""
    if value is None or isinstance(value, dict):
        return True
    return kind != "api" and isinstance(value, list) and (not value or any(isinstance(item, dict) for item in value))


_API_SECTION_KEYS = frozenset({"collections", "global_defaults"})


def yaml_section_kinds(data: object) -> set[SectionKind]:
    """The sections a project YAML holds, each in its own shape.

    A data file beside the project may use one of these words as a key (``elements: [Hydrogen, Helium]``), so a key
    counts only when it holds a mapping, or for named entries a list with a mapping in it; API definitions are always
    a mapping. A key with no value still counts, so its reader reports the empty section as before. An api key that
    holds anything beside top-level ``collections:`` or ``global_defaults:`` counts too, as ``api_data_from`` reads that
    document whole.
    """
    if not isinstance(data, dict):
        return set()
    kinds = {kind for key, value in data.items() if (kind := yaml_section_name(key)) and _shaped(kind, value)}
    if _API_SECTION_KEYS & data.keys() and any(yaml_section_name(key) == "api" for key in data):
        kinds.add("api")
    return kinds


_NOT_API_DEFINITIONS = "API definitions must be a mapping, with collections: and optionally global_defaults:"


def api_data_from(data: object, source: str = "api_data", hint: Optional[str] = None) -> ApiData:
    """The API definitions a document holds at its top level and under its api keys, as one ``ApiData``; an invalid or
    inconsistent one raises E0501 naming ``source`` and what is wrong (``parse_api_data``).

    Top-level ``collections:`` and ``global_defaults:`` come first, then every api key holding a mapping, in file
    order. Beside top-level definitions an api key holds definitions only if its mapping holds one of them too; any
    other api key there is data, as discovery reads it (``apis: [users]`` beside ``collections:``, or an ``api:`` with
    no value above unindented definitions). An api key holding no mapping in a document with neither top-level key is
    refused. Every document, from a project file, ``optics serve`` or ``Optics.add_api``, goes through
    ``merge_api_parts``, so a global header one part writes in two cases is refused, or kept in one spelling, there
    too.
    """
    with api_schema.one_deadline():
        return _api_data_from(data, source, hint)


def _api_data_from(data: object, source: str, hint: Optional[str]) -> ApiData:
    def refused(message: str) -> OpticsError:
        return OpticsError(Code.E0501, message=f"{source}: {message}", hint=hint)

    if not isinstance(data, dict):
        raise refused(_NOT_API_DEFINITIONS)
    top_level = {key: value for key, value in data.items() if key in _API_SECTION_KEYS}
    sections = {key: value for key, value in data.items() if yaml_section_name(key) == "api"}
    defining = {
        key: value for key, value in sections.items()
        if isinstance(value, dict) and (_API_SECTION_KEYS & value.keys() or not top_level)
    }
    if sections and not top_level and not defining:
        raise refused(_NOT_API_DEFINITIONS)
    parts = [("the top level", top_level)] if top_level else []
    parts += [(f"'{key}:'", value) for key, value in defining.items()]
    return merge_api_parts(((where, parse_api_data(value, source, hint)) for where, value in parts), refused)


def merge_api_parts(parts: Iterable[tuple[str, ApiData]], refuse: Callable[[str], Exception]) -> ApiData:
    """The API definitions of ``parts``, each named by where it is written, as one ``ApiData``.

    A collection may be split across parts: each adds its APIs and global headers. What a run sends must not depend
    on the order the parts are read in, so ``refuse`` stops the merge, naming where each is written, at an API defined
    twice or a collection given two base URLs or two values of one global header (its name compared without case, as
    HTTP does, so one part can write it twice). A global header keeps the first spelling of its name, so a request's
    own header replaces it whatever case either is written in. What no request reads (a collection's display name,
    ``global_defaults`` keys) takes the later part's value.
    """
    merged = ApiData()
    first: dict[tuple[str, ...], tuple[str, object]] = {}
    for where, part in parts:
        _refuse_what_differs(first, where, part, refuse)
        _add_part(merged, part)
    return merged


def _refuse_what_differs(
    first: dict[tuple[str, ...], tuple[str, object]], where: str, part: ApiData, refuse: Callable[[str], Exception],
) -> None:
    """Record where ``part`` first sends each thing, and raise ``refuse`` at one an earlier part sends otherwise."""
    for sent in _sent_facts(part):
        if sent.key not in first:
            first[sent.key] = (where, sent.value)
            continue
        earlier, value = first[sent.key]
        if sent.defined_once or value != sent.value:
            places = f"twice in {where}" if earlier == where else f"in {earlier} and {where}"
            raise refuse(f"{sent.conflict} {places}. {sent.fix}")


def _add_part(merged: ApiData, part: ApiData) -> None:
    merged.global_defaults.update(part.global_defaults)
    for name, collection in part.collections.items():
        if name not in merged.collections:
            merged.collections[name] = collection.model_copy(update={"global_headers": {}, "apis": {}})
        into = merged.collections[name]
        into.name = collection.name
        spelled = {header.casefold() for header in into.global_headers}
        for header, value in collection.global_headers.items():
            if header.casefold() not in spelled:
                into.global_headers[header] = value
                spelled.add(header.casefold())
        into.apis.update(collection.apis)


class _Sent(NamedTuple):
    """One thing ``Invoke API`` sends from a part, with what two values of it are and how to fix that."""
    key: tuple[str, ...]
    value: object
    conflict: str
    fix: str
    # An API defined twice is refused even word for word, as a test case defined twice is.
    defined_once: bool = False


def _sent_facts(part: ApiData) -> Iterator[_Sent]:
    for name, collection in part.collections.items():
        yield _Sent(
            ("base_url", name), collection.base_url, f"API collection '{name}' has a different base_url",
            "Give it one base_url, or give the collections different names.",
        )
        for header, value in collection.global_headers.items():
            yield _Sent(
                ("header", name, header.casefold()), value,
                f"API collection '{name}' sets global header '{header}' to different values",
                "Set it once: a header's name is the same in any case.",
            )
        for api in collection.apis:
            yield _Sent(("api", name, api), None, f"API '{name}.{api}' is defined", "Keep one, or rename one.", defined_once=True)


def yaml_items(written: object) -> list:
    """What a YAML test case or module holds, written as a list or as one string."""
    items = [written] if isinstance(written, str) else written
    return [item for item in items if item is not None] if isinstance(items, list) else []


_QUOTE_THE_STEP = "Put the whole step in quotes, for example - \"Assert Text ${total} Total: 5\"."


def yaml_steps(written: object, where: str) -> list[str]:
    """A YAML module's steps, written as a list or as one string; empty items are dropped.

    A step that YAML read as a mapping or a list (an unquoted ``": "``, ``[`` or ``{``) is refused:
    its text cannot be rebuilt, and running or dropping it would pass the module without that step.
    """
    if isinstance(written, dict):
        raise OpticsError(
            Code.E0503,
            message=f"{where} is written as {written!r}, which YAML reads as a mapping, not as its steps.",
            hint=_QUOTE_THE_STEP,
        )
    steps = []
    for item in yaml_items(written):
        if isinstance(item, (dict, list)):
            shape = "mapping" if isinstance(item, dict) else "list"
            raise OpticsError(
                Code.E0503,
                message=f"{where} has the step {item!r}, which YAML reads as a {shape}, not as one step.",
                hint=_QUOTE_THE_STEP,
            )
        if step := str(item).strip():
            steps.append(step)
    return steps


_PARAM = re.compile(r"param(_.*|\d+)|module_step#\d+")


def param_columns(columns: Iterable[str]) -> list[str]:
    """The columns a modules row's params are read from, in column order: the param_* and param<n> columns and the
    cells past the header that continue module_step."""
    return [key for key in columns if _PARAM.fullmatch(key)]


def modules_from_rows(rows: list[CsvRow], source: str = "<csv>") -> dict:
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


def elements_from_rows(rows: list[CsvRow], source: str = "<csv>") -> dict:
    """Element name to its locators, in fallback order, from ``Element_Name,Element_ID`` rows of ``source``.
    A row with a locator but no name is refused, since its locator would be dropped."""
    for row in rows:
        if _element_ids(row) and not row.get("element_name", "").strip():
            raise OpticsError(Code.E0503, message=(
                f"{source} row {row.number} holds a locator but no Element_Name. "
                "Write the element's name in that row: a name does not carry over from the row above."
            ))
    return {name: ids for name, ids in named_locators(rows).items() if ids}


_SAVE_AS_UTF_8 = "Save it as UTF-8 CSV, then re-run."


class CSVDataReader(DataReader):
    """Concrete implementation of DataReader for CSV files."""

    def read_file(self, file_path: str) -> list[CsvRow]:
        """Read a CSV file and return its rows, keyed as ``csv_rows`` keys them. A file that is not UTF-8 text, or that
        the csv module cannot read, is refused, not left to fail a step."""
        try:
            with open(file_path, "r", encoding="utf-8-sig") as f:
                text = f.read()
        except UnicodeDecodeError as e:
            raise OpticsError(Code.E0503, message=f"{file_path} is not UTF-8 text", hint=_SAVE_AS_UTF_8, cause=e) from e
        if "\x00" in text:
            raise OpticsError(Code.E0503, message=f"{file_path} holds a NUL byte, so it is not CSV text", hint=_SAVE_AS_UTF_8)
        try:
            return csv_rows(io.StringIO(text), file_path)
        except csv.Error as e:
            raise OpticsError(Code.E0503, message=f"{file_path} cannot be read as CSV", cause=e) from e

    def read_test_cases(self, file_path: str) -> dict:
        """Read a CSV file containing test cases and return a dictionary mapping
        each test case to its list of test steps.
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
        """Read a CSV file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        ``module_names`` is unused because a CSV keeps each param in its own column, so
        the keyword name never has to be told from a module reference.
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
        """Read a CSV file containing element information and return a dictionary mapping
        element names to a list of their corresponding element IDs (for fallback support).
        """
        if not file_path:
            return {}
        return elements_from_rows(self.read_file(file_path), file_path)

    def read_error_definitions(self, file_path: str) -> dict:
        """Read error_code, match_string, description, severity columns from a CSV file.

        ``match_string`` is matched against each on-screen text by its whole
        words, in any case (not a regex). Each row is one definition, so rows that
        share a code give that code several match strings.
        """
        result: dict[str, list[dict[str, str]]] = {}
        rows = self.read_file(file_path)
        for row in rows:
            code = row.get("error_code", "").strip()
            match_string = row.get("match_string", "").strip()
            if code and match_string:
                result.setdefault(code, []).append({
                    "match_string": match_string,
                    "description": row.get("description", "").strip(),
                    "severity": row.get("severity", "").strip(),
                })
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


# An API file's header maps, with and without its top-level ``api`` key.
_API_HEADER_PATHS = frozenset(
    prefix + path
    for prefix in ((), ("api",))
    for path in (("collections", ANY_KEY, "global_headers"), ("collections", ANY_KEY, "apis", ANY_KEY, "request", "headers"))
)


def load_api_yaml(path: str) -> Any:
    """An API file's content. A header is text, so its headers keep the text written where YAML would read a number,
    a boolean or a date: ``X-Version: 1.10`` goes as 1.10, not 1.1."""
    return load_project_yaml(path, _API_HEADER_PATHS)


class YAMLDataReader(DataReader):
    """Concrete implementation of DataReader for YAML files."""

    def read_file(self, file_path: str) -> dict:
        """Read a YAML file and return its contents as a dictionary."""
        try:
            return load_project_yaml(file_path) or {}
        except yaml.YAMLError as e:
            internal_logger.error(f"Error parsing YAML file {file_path}: {e}")
            return {}

    def read_test_cases(self, file_path: str) -> dict:
        """Read a YAML file containing test cases and return a dictionary mapping
        each test case to its list of test steps.
        """
        test_cases = {}
        for name, written in yaml_section(self.read_file(file_path), "test_cases", file_path):
            name = str(name).strip()
            named = (_test_case_step(step, f"{file_path}: test case '{name}'") for step in yaml_items(written))
            steps = [step for step in named if step]
            if name and steps:
                test_cases[name] = steps
        return test_cases

    def _process_module_steps(
        self, steps: List[str], module_names: Optional[Set[str]] = None, *, where: str
    ) -> List[Tuple[str, List[str]]]:
        """Process a list of module steps into a list of (keyword, params) tuples."""
        module_steps = []
        for step in steps:
            keyword, params = parse_module_step(step, module_names)
            if not keyword:
                raise OpticsError(
                    Code.E0503,
                    message=f"{where} has the step {step!r}, which names no keyword or module before its first ${{...}}.",
                    hint="Start the step with its keyword, for example - Evaluate ${total} 1 + 1.",
                )
            module_steps.append((keyword, params))
        return module_steps

    def read_modules(
        self, file_path: str, module_names: Optional[Set[str]] = None
    ) -> Dict[str, List[Tuple[str, List[str]]]]:
        """Read a YAML file containing module information and return a dictionary mapping
        module names to lists of tuples (module_step, params).

        ``module_names`` should hold every module name in the project; without it only
        this file's own names are known, and a step referencing a keyword-shaped module
        defined in another file (e.g., ``Sleep Well``) would be read as the keyword
        ``Sleep``.
        """
        entries = yaml_section(self.read_file(file_path), "modules", file_path)
        # This file's own names as well, gathered before any step is parsed: a step may
        # reference a module defined below it.
        known_modules = set(module_names or ()) | {str(name).strip() for name, _ in entries if str(name).strip()}
        modules = {}
        for name, written in entries:
            name = str(name).strip()
            where = f"{file_path}: module '{name}'"
            steps = yaml_steps(written, where)
            if not name or not steps:
                internal_logger.warning(f"Warning: Module '{name}' is empty or invalid")
                continue
            modules[name] = self._process_module_steps(steps, known_modules, where=where)
        return modules

    def read_module_names(self, file_path: str) -> Set[str]:
        """Read only the module keys, so the project-wide names pass does not parse, and
        warn about, every step that the parse pass reads again."""
        entries = yaml_section(self.read_file(file_path), "modules", file_path)
        return {str(name).strip() for name, _ in entries if str(name).strip()}

    def read_elements(self, file_path: Optional[str]) -> dict:
        """Read a YAML file containing element information and return a dictionary mapping
        element names to a list of their corresponding element IDs (for fallback support).
        """
        if not file_path:
            return {}
        elements = {}
        for name, value in yaml_section(self.read_file(file_path), "elements", file_path):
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

    def read_api_data(self, file_path: str) -> ApiData:
        """The API definitions of one YAML file (``api_data_from``); one without valid, consistent ones raises E0501."""
        try:
            data = load_api_yaml(file_path) or {}
        except yaml.YAMLError as e:
            internal_logger.error(f"Error parsing YAML file {file_path}: {e}")
            data = {}
        api_data = api_data_from(data, file_path)
        internal_logger.debug(f"YAMLDataReader: API collections read from {file_path}: {sorted(api_data.collections)}")
        return api_data


def merge_dicts(dict1: Dict, dict2: Dict, data_type: str) -> Dict:
    """Merge two dictionaries, logging warnings tagged with ``data_type`` (e.g., ``'test_cases'``, ``'modules'``, ``'elements'``) for duplicate keys."""
    merged = dict1.copy()
    for key, value in dict2.items():
        if key in merged:
            internal_logger.warning(
                f"Duplicate {data_type} key '{key}' found. Keeping value from second source.")
        merged[key] = value
    return merged


def read_api_files(file_paths: Iterable[str], root: str) -> ApiData:
    """The API definitions of the files, merged by ``merge_api_parts`` in path order, so the file system's listing
    order changes nothing; a conflict raises E0503 naming the files relative to ``root``."""
    reader = YAMLDataReader()
    in_order = sorted(file_paths, key=lambda path: os.path.normpath(path).split(os.sep))
    return merge_api_parts(
        ((os.path.relpath(path, root), reader.read_api_data(path)) for path in in_order),
        refuse=lambda message: OpticsError(Code.E0503, message=message, hint="Fix those API files, then re-run."),
    )


def read_popup_rules(file_path: str) -> List[PopupRule]:
    """Rules from a ``popup_rules.json`` file; a file that cannot be read stops the run with E0501."""
    try:
        with open(file_path, encoding="utf-8") as f:
            raw = parse_json(f.read(), file_path)
    except (OSError, json.JSONDecodeError) as e:
        raise OpticsError(Code.E0501, message=f"{file_path}: cannot read popup rules ({e})") from e
    return parse_popup_rules(raw, file_path)


def _named_once(entries: list[tuple[str, object]], section: str, file_path: str) -> list[tuple[str, object]]:
    """The entries, unless a name is written twice: a dict would keep only the last, and the first would never run."""
    seen: set[str] = set()
    for name, _ in entries:
        name = str(name).strip()
        if name in seen:
            kind = section.removesuffix("s").replace("_", " ")
            raise OpticsError(
                Code.E0501,
                message=f"{file_path}: {kind} '{name}' is written twice; only the last would be read.",
                hint="Rename one, or merge them into one entry.",
            )
        if name:
            seen.add(name)
    return entries
