"""Pure in-process 3270 screen buffer model, field pairing, XML projection, and CRT renderer."""

from __future__ import annotations

import codecs
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Optional
import cv2
import numpy as np
from lxml import etree

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError

CELL_W = 10
CELL_H = 20
CRT_BG_BGR = (16, 20, 16)
_CURSOR_BGR = (48, 120, 48)
_INPUT_LINE_BGR = (56, 92, 56)

_COLOR_NAMES: dict[int, str] = {
    0x00: "default",
    0xF0: "neutral",
    0xF1: "blue",
    0xF2: "red",
    0xF3: "pink",
    0xF4: "green",
    0xF5: "turquoise",
    0xF6: "yellow",
    0xF7: "white",
}
_COLOR_BGR: dict[int, tuple[int, int, int]] = {
    0x00: (64, 240, 64),
    0xF0: (64, 240, 64),
    0xF1: (255, 160, 80),
    0xF2: (80, 80, 255),
    0xF3: (255, 110, 255),
    0xF4: (64, 240, 64),
    0xF5: (240, 240, 70),
    0xF6: (70, 255, 255),
    0xF7: (245, 245, 245),
}
_HIGHLIGHT_NAMES: dict[int, str] = {0x00: "none", 0xF1: "blink", 0xF2: "reverse", 0xF4: "underscore"}
_POS_RE = re.compile(r"^\s*pos\s*=\s*(\d+)\s*,\s*(\d+)\s*$", re.IGNORECASE)
_PF_TOKEN_RE = re.compile(r"\b(P?F(?:1\d|2[0-4]|[1-9]))[=:]", re.IGNORECASE)
_FIELD_PREFIXES = ("field=", "label=")


def _clean_caption(text: str) -> str:
    return text.strip().rstrip(" \t\r\n.:=>-")


def _decode_plane(plane_dc: bytes, plane_cs: bytes, encoding: str, charsets: Mapping[int, str]) -> list[str]:
    """Decode each cell of ``plane_dc`` to a single visible character (NUL -> space).

    A cell in another character set, such as a Graphic Escape (GE) line-drawing character in set ``0xF1``, is
    decoded with that set's code page, as ``tnz`` decodes it.
    """
    decoders: dict[int, Any] = {}
    chars: list[str] = []
    for byte, charset in zip(plane_dc, plane_cs):
        if byte == 0:
            chars.append(" ")
            continue
        if charset not in decoders:
            decoders[charset] = codecs.getincrementaldecoder(charsets.get(charset, encoding))(errors="replace")
        ch = decoders[charset].decode(bytes([byte]), final=False)
        chars.append(ch if ch and ch.isprintable() else " ")
    return chars


def _field_owners(plane_fa: bytes, size: int) -> Optional[list[int]]:
    """The address of the field attribute each cell belongs to, or ``None`` on a screen with no fields."""
    owner = next((addr for addr in range(size - 1, -1, -1) if plane_fa[addr]), None)
    if owner is None:
        return None
    owners: list[int] = []
    for addr in range(size):
        if plane_fa[addr]:
            owner = addr
        owners.append(owner)
    return owners


def _inherit(plane: bytes, owners: Optional[list[int]], size: int) -> bytes:
    """Each cell's extended attribute; a cell with none (``0x00``) takes its field's, which Start Field Extended
    stores on the field attribute cell."""
    if owners is None:
        return bytes(plane[:size])
    return bytes(plane[addr] or plane[owners[addr]] for addr in range(size))


def _cell_bounds(
    row: int,
    col: int,
    length: int,
    cols: int,
    cell_w: int = CELL_W,
    cell_h: int = CELL_H,
    row_span: int = 1,
) -> tuple[tuple[int, int], tuple[int, int]]:
    span = max(1, min(length, cols - col + 1))
    rows = max(1, row_span)
    x1 = (col - 1) * cell_w
    y1 = (row - 1) * cell_h
    return (x1, y1), (x1 + span * cell_w, y1 + rows * cell_h)


@dataclass(frozen=True)
class Field3270:
    """One 3270 field (or unformatted line) with hardware attributes and optional caption pairing."""

    id: str
    index: int
    row: int
    col: int
    end_row: int
    end_col: int
    start_addr: int
    length: int
    text: str
    protected: bool
    numeric: bool
    intensified: bool
    non_display: bool
    mdt: bool
    filled: bool
    focused: bool
    color: str
    highlight: str
    label: str = ""
    paired_id: str = ""

    def bbox(self, cols: int, cell_w: int = CELL_W, cell_h: int = CELL_H) -> tuple[tuple[int, int], tuple[int, int]]:
        if self.end_row > self.row and self.end_col >= self.col and self.id.startswith("region_"):
            return _cell_bounds(
                self.row,
                self.col,
                max(1, self.end_col - self.col + 1),
                cols,
                cell_w,
                cell_h,
                row_span=self.end_row - self.row + 1,
            )
        return _cell_bounds(self.row, self.col, self.length, cols, cell_w, cell_h)


@dataclass(frozen=True)
class PFKey:
    """One parsed PF-key legend entry (e.g. ``F3=Exit`` -> ``PF3``)."""

    key: str
    label: str
    row: int
    col: int
    end_col: int

    def bbox(self, cols: int, cell_w: int = CELL_W, cell_h: int = CELL_H) -> tuple[tuple[int, int], tuple[int, int]]:
        return _cell_bounds(self.row, self.col, max(1, self.end_col - self.col + 1), cols, cell_w, cell_h)


Element3270 = Field3270 | PFKey


def _parse_pf_keys(lines: tuple[str, ...]) -> tuple[PFKey, ...]:
    keys: list[PFKey] = []
    for row_idx, line in enumerate(lines, start=1):
        matches = list(_PF_TOKEN_RE.finditer(line))
        for idx, match in enumerate(matches):
            next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
            chunk = line[match.end() : next_start]
            label = chunk.split("  ", 1)[0].strip().rstrip(" .,:;")
            if not label:
                continue
            raw_aid = match.group(1).upper()
            aid = raw_aid if raw_aid.startswith("PF") else f"P{raw_aid}"
            offset = chunk.find(label)
            end_col = match.end() + (offset if offset >= 0 else 0) + len(label)
            keys.append(PFKey(key=aid, label=label, row=row_idx, col=match.start() + 1, end_col=end_col))
    return tuple(keys)


def _normalize_aid(target: str) -> str:
    """A key name as the AID it sends: ``F3`` and ``PF3`` are both ``PF3``."""
    norm = target.upper()
    return f"P{norm}" if norm.startswith("F") and norm[1:].isdigit() else norm


def _pfkey_to_row(pf_key: PFKey, keys: tuple[PFKey, ...], cols: int, cell_w: int, cell_h: int) -> dict:
    (x1, y1), (x2, y2) = pf_key.bbox(cols, cell_w, cell_h)
    # ``key=<label>`` resolves by AID first, so a label another key uses as its AID must not be advertised that way.
    label = pf_key.label.casefold()
    label_is_unique = sum(k.label.casefold() == label for k in keys) == 1
    label_is_other_aid = any(k is not pf_key and k.key == _normalize_aid(pf_key.label) for k in keys)
    loc = (
        f"key={pf_key.label}"
        if label_is_unique and not label_is_other_aid
        else f"//key[@aid='{pf_key.key}'][@row='{pf_key.row}']"
    )
    return {
        "text": pf_key.label,
        "hint": pf_key.key,
        "bounds": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        "act": ["tap"],
        "loc": loc,
        "extra": {"class": "PFKey", "aid": pf_key.key},
    }


def _unformatted_fields(rows: int, cols: int, curadd: int, chars: list[str]) -> list[Field3270]:
    return [
        Field3270(
            id=f"line{r + 1}",
            index=r,
            row=r + 1,
            col=1,
            end_row=r + 1,
            end_col=cols,
            start_addr=r * cols,
            length=cols,
            text="".join(chars[r * cols : (r + 1) * cols]).rstrip(),
            protected=False,
            numeric=False,
            intensified=False,
            non_display=False,
            mdt=False,
            filled=any(ch != " " for ch in chars[r * cols : (r + 1) * cols]),
            focused=(curadd // cols) == r,
            color="default",
            highlight="none",
        )
        for r in range(rows)
    ]


def _read_field_text(
    positions: list[int], non_display: bool, plane_dc: bytes, chars: list[str]
) -> tuple[str, bool]:
    if non_display:
        filled = any(plane_dc[p] not in (0, 0x40) for p in positions)
        for p in positions:
            chars[p] = " "
        return "", filled
    raw_text = "".join(chars[p] for p in positions).rstrip()
    return raw_text, bool(raw_text.strip())


def _extract_raw_fields(
    rows: int,
    cols: int,
    curadd: int,
    plane_fa: bytes,
    plane_dc: bytes,
    plane_fg: bytes,
    plane_eh: bytes,
    chars: list[str],
) -> tuple[list[Field3270], bool]:
    size = rows * cols
    fa_addrs = [i for i, val in enumerate(plane_fa[:size]) if val != 0]
    if not fa_addrs:
        return _unformatted_fields(rows, cols, curadd, chars), False

    fields: list[Field3270] = []
    for idx, fa_addr in enumerate(fa_addrs):
        fa = plane_fa[fa_addr]
        next_addr = fa_addrs[(idx + 1) % len(fa_addrs)]
        start_addr = (fa_addr + 1) % size
        span = (next_addr - start_addr) % size
        if span == 0 and len(fa_addrs) == 1:
            span = size - 1
        end_addr = (start_addr + max(0, span - 1)) % size
        positions = [(start_addr + offset) % size for offset in range(span)]
        disp_bits = fa & 0x0C
        non_display = disp_bits == 0x0C
        text, filled = _read_field_text(positions, non_display, plane_dc, chars)
        row, col = (start_addr // cols) + 1, (start_addr % cols) + 1
        end_row, end_col = (end_addr // cols) + 1, (end_addr % cols) + 1
        fields.append(
            Field3270(
                id=f"r{row}c{col}",
                index=idx,
                row=row,
                col=col,
                end_row=end_row,
                end_col=end_col,
                start_addr=start_addr,
                length=span,
                text=text,
                protected=bool(fa & 0x20),
                numeric=bool(fa & 0x10),
                intensified=disp_bits == 0x08,
                non_display=non_display,
                mdt=bool(fa & 0x01),
                filled=filled,
                focused=curadd in positions or curadd == fa_addr,
                color=_COLOR_NAMES.get(plane_fg[start_addr] if span else 0, "default"),
                highlight=_HIGHLIGHT_NAMES.get(plane_eh[start_addr] if span else 0, "none"),
            )
        )
    return fields, True


def _assign_caption_pass(
    fields: list[Field3270],
    inputs: list[Field3270],
    paired_target: dict[int, str],
    caption_for: dict[int, str],
    finder: Any,
) -> None:
    for cap in fields:
        caption = _clean_caption(cap.text)
        if not cap.protected or not caption or cap.index in paired_target:
            continue
        target = finder(cap, fields, inputs, caption_for)
        if target is not None:
            paired_target[cap.index] = target.id
            caption_for[target.index] = caption


def _pair_captions(fields: list[Field3270]) -> list[Field3270]:
    """Pair protected caption fields with same-row right inputs first, then row-below aligned inputs."""
    paired_target: dict[int, str] = {}
    caption_for: dict[int, str] = {}
    inputs = [f for f in fields if not f.protected and f.length > 0]
    _assign_caption_pass(fields, inputs, paired_target, caption_for, _same_row_input)
    _assign_caption_pass(fields, inputs, paired_target, caption_for, _below_row_input)
    return [
        Field3270(
            **{
                **f.__dict__,
                "label": caption_for.get(f.index, f.label),
                "paired_id": paired_target.get(f.index, f.paired_id),
            }
        )
        for f in fields
    ]


def _same_row_input(
    cap: Field3270, all_fields: list[Field3270], inputs: list[Field3270], taken: dict[int, str]
) -> Optional[Field3270]:
    same_row = [inp for inp in inputs if inp.row == cap.row and inp.col > cap.col and inp.index not in taken]
    if not same_row:
        return None
    candidate = min(same_row, key=lambda inp: inp.col)
    blocker = any(
        other.protected and _clean_caption(other.text) and cap.col < other.col < candidate.col
        for other in all_fields
        if other.row == cap.row
    )
    return None if blocker else candidate


def _below_row_input(
    cap: Field3270, _all_fields: list[Field3270], inputs: list[Field3270], taken: dict[int, str]
) -> Optional[Field3270]:
    below = [
        inp for inp in inputs
        if inp.row == cap.row + 1 and abs(inp.col - cap.col) <= 2 and inp.index not in taken
    ]
    return min(below, key=lambda inp: abs(inp.col - cap.col)) if below else None


def _field_cls_name(field: Field3270, *, include_label: bool = False) -> str:
    if field.non_display and not field.protected:
        return "SecretField"
    if not field.protected:
        return "FieldInput"
    return "FieldLabel" if include_label and field.paired_id else "FieldText"


def _field_locator(field: Field3270, label_counts: dict[str, int]) -> str:
    if field.label and label_counts.get(field.label, 0) == 1:
        return f"//field[@label={utils.xpath_literal(field.label)}]"
    return f"//field[@id='{field.id}']"


def _field_to_row(field: Field3270, label_counts: dict[str, int], cols: int, cell_w: int, cell_h: int) -> dict:
    (x1, y1), (x2, y2) = field.bbox(cols, cell_w, cell_h)
    cls_name = _field_cls_name(field)
    extra: dict = {"class": cls_name, "id": field.id}
    if field.non_display:
        extra["password"] = True
    entry: dict = {
        "text": field.label if field.non_display else (field.label or field.text.strip()),
        "hint": field.label,
        "bounds": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        "act": [] if field.protected else ["input"],
        "loc": _field_locator(field, label_counts),
        "extra": extra,
    }
    if cls_name == "SecretField":
        entry["filled"] = field.filled
    elif cls_name == "FieldInput" and field.text.strip():
        entry["value"] = field.text.strip()
    return entry


def _line_to_field(node: etree._Element, cols: int) -> Optional[Field3270]:
    if node.tag != "line" or not node.get("row"):
        return None
    row_num = int(node.get("row"))
    line_text = node.get("text") or ""
    return Field3270(
        id=f"line{row_num}",
        index=row_num - 1,
        row=row_num,
        col=1,
        end_row=row_num,
        end_col=cols,
        start_addr=(row_num - 1) * cols,
        length=cols,
        text=line_text,
        protected=True,
        numeric=False,
        intensified=False,
        non_display=False,
        mdt=False,
        filled=bool(line_text.strip()),
        focused=False,
        color="default",
        highlight="none",
    )


@dataclass(frozen=True)
class Screen3270:
    """Immutable snapshot of a 3270 screen with XML, compact rows, locators, and BGR render."""

    rows: int
    cols: int
    cursor_row: int
    cursor_col: int
    locked: bool
    formatted: bool
    model: str
    lu_name: str
    fields: tuple[Field3270, ...]
    lines: tuple[str, ...]
    fg_grid: bytes
    bg_grid: bytes
    eh_grid: bytes
    masked_chars: str
    pf_keys: tuple[PFKey, ...] = ()

    @classmethod
    def from_planes(
        cls,
        rows: int,
        cols: int,
        curadd: int,
        locked: bool,
        plane_fa: bytes,
        plane_dc: bytes,
        plane_fg: bytes,
        plane_bg: bytes,
        plane_eh: bytes,
        *,
        encoding: str = "cp037",
        model: str = "",
        lu_name: str = "",
        plane_cs: Optional[bytes] = None,
        charsets: Optional[Mapping[int, str]] = None,
    ) -> Screen3270:
        size = rows * cols
        owners = _field_owners(plane_fa, size)
        fg, bg, eh = (_inherit(plane, owners, size) for plane in (plane_fg, plane_bg, plane_eh))
        chars = _decode_plane(plane_dc[:size], plane_cs or bytes(size), encoding, charsets or {})
        raw_fields, formatted = _extract_raw_fields(rows, cols, curadd, plane_fa, plane_dc, fg, eh, chars)
        paired = _pair_captions(raw_fields) if formatted else raw_fields
        masked = "".join(chars)
        lines = tuple(masked[r * cols : (r + 1) * cols].rstrip() for r in range(rows))
        return cls(
            rows=rows,
            cols=cols,
            cursor_row=(curadd // cols) + 1,
            cursor_col=(curadd % cols) + 1,
            locked=locked,
            formatted=formatted,
            model=model,
            lu_name=lu_name,
            fields=tuple(paired),
            lines=lines,
            fg_grid=fg,
            bg_grid=bg,
            eh_grid=eh,
            masked_chars=masked,
            pf_keys=_parse_pf_keys(lines),
        )

    def field_by_id(self, field_id: str) -> Optional[Field3270]:
        return next((f for f in self.fields if f.id == field_id), None)

    def resolve_input_field(self, field: Field3270) -> Optional[Field3270]:
        if field.protected and not field.paired_id:
            # A protected line or label with no input beside it; a same-id field on this screen is another target.
            return None
        fresh = self.field_by_id(field.id) or field
        if not fresh.protected:
            return fresh
        return self.field_by_id(fresh.paired_id) if fresh.paired_id else None

    def field_at(self, row: int, col: int) -> Optional[Field3270]:
        if not (1 <= row <= self.rows and 1 <= col <= self.cols):
            raise OpticsError(Code.E0205, message=f"Terminal position ({row}, {col}) is outside {self.rows}x{self.cols}.")
        addr = (row - 1) * self.cols + (col - 1)
        for field in self.fields:
            end = field.start_addr + field.length
            if field.start_addr <= addr < end:
                return field
            if end > self.rows * self.cols and addr < (end % (self.rows * self.cols)):
                return field
        return None

    def _xml_root(self, cell_w: int = CELL_W, cell_h: int = CELL_H) -> etree._Element:
        root = etree.Element(
            "screen",
            rows=str(self.rows),
            cols=str(self.cols),
            model=self.model,
            lu=self.lu_name,
            cursor_row=str(self.cursor_row),
            cursor_col=str(self.cursor_col),
            locked=str(self.locked).lower(),
            formatted=str(self.formatted).lower(),
            width=str(self.cols * cell_w),
            height=str(self.rows * cell_h),
        )
        fields_el = etree.SubElement(root, "fields")
        for f in self.fields:
            (x1, y1), (x2, y2) = f.bbox(self.cols, cell_w, cell_h)
            cls_name = _field_cls_name(f, include_label=True)
            etree.SubElement(
                fields_el,
                "field",
                id=f.id,
                row=str(f.row),
                col=str(f.col),
                end_row=str(f.end_row),
                end_col=str(f.end_col),
                length=str(f.length),
                index=str(f.index),
                **{"class": cls_name},
                text=f.text,
                value="" if f.protected else f.text,
                label=f.label,
                hint=f.label,
                paired_id=f.paired_id,
                protected=str(f.protected).lower(),
                editable=str(not f.protected).lower(),
                enabled=str(not f.protected).lower(),
                numeric=str(f.numeric).lower(),
                **{"non-display": str(f.non_display).lower()},
                password=str(f.non_display).lower(),
                filled=str(f.filled).lower(),
                focused=str(f.focused).lower(),
                color=f.color,
                highlight=f.highlight,
                bounds=f"[{x1},{y1}][{x2},{y2}]",
            )
        lines_el = etree.SubElement(root, "lines")
        for idx, line_text in enumerate(self.lines, start=1):
            (lx1, ly1), (lx2, ly2) = _cell_bounds(idx, 1, self.cols, self.cols, cell_w, cell_h)
            etree.SubElement(lines_el, "line", id=f"line{idx}", row=str(idx), text=line_text, bounds=f"[{lx1},{ly1}][{lx2},{ly2}]")
        keys_el = etree.SubElement(root, "keys")
        for k in self.pf_keys:
            (kx1, ky1), (kx2, ky2) = k.bbox(self.cols, cell_w, cell_h)
            etree.SubElement(
                keys_el,
                "key",
                id=f"key_{k.key}_{k.row}",
                aid=k.key,
                label=k.label,
                row=str(k.row),
                col=str(k.col),
                bounds=f"[{kx1},{ky1}][{kx2},{ky2}]",
            )
        return root

    def to_xml(self, cell_w: int = CELL_W, cell_h: int = CELL_H) -> str:
        return etree.tostring(self._xml_root(cell_w, cell_h), encoding="unicode", pretty_print=True)

    def to_interactive_elements(self, compact: bool = False, cell_w: int = CELL_W, cell_h: int = CELL_H) -> list[dict]:
        """Return Optics-compatible rows with PascalCase ``cls`` and locator strings."""
        label_counts: dict[str, int] = {}
        for f in self.fields:
            if f.label:
                label_counts[f.label] = label_counts.get(f.label, 0) + 1
        rows = [
            _field_to_row(f, label_counts, self.cols, cell_w, cell_h)
            for f in self.fields
            if (not f.protected or f.text.strip()) and not (compact and f.paired_id)
        ]
        rows.extend(_pfkey_to_row(k, self.pf_keys, self.cols, cell_w, cell_h) for k in self.pf_keys)
        return rows

    def locate(self, element: str, *, strict: bool = False) -> list[Element3270]:
        """Locate all matching ``Field3270`` or ``PFKey`` handles in screen order."""
        raw = element.strip()
        lower = raw.lower()
        pos_match = _POS_RE.match(raw)
        if pos_match:
            found = self.field_at(int(pos_match.group(1)), int(pos_match.group(2)))
            return [found] if found else []
        if lower.startswith("region="):
            return self._locate_region(raw.split("=", 1)[1])
        if lower.startswith("key="):
            return self._locate_pf_key(raw.split("=", 1)[1].strip(), strict=strict)
        if lower.startswith("value="):
            return self._locate_by_value(raw.split("=", 1)[1].strip(), strict=strict)
        if lower.startswith(_FIELD_PREFIXES):
            return self._locate_by_label(raw.split("=", 1)[1].strip(), strict=strict)
        resolved = utils.resolve_locator(raw)
        if utils.determine_element_type(resolved) == "XPath":
            return self._locate_by_xpath(resolved)
        query = resolved[5:].strip() if resolved.lower().startswith("text=") else resolved
        return self._locate_by_text(query, strict=strict)

    def _locate_region(self, coords: str) -> list[Field3270]:
        parts = [p.strip() for p in coords.split(",")]
        if len(parts) != 4 or not all(p.isdigit() for p in parts):
            raise OpticsError(Code.E0205, message=f"Invalid region '{coords}'; expected region=r1,c1,r2,c2.")
        r1, c1, r2, c2 = map(int, parts)
        if not (1 <= r1 <= r2 <= self.rows and 1 <= c1 <= c2 <= self.cols):
            raise OpticsError(Code.E0205, message=f"Region ({r1},{c1},{r2},{c2}) is outside {self.rows}x{self.cols}.")
        return [self._region(r1, c1, r2, c2)]

    def _region(self, r1: int, c1: int, r2: int, c2: int) -> Field3270:
        slice_text = "\n".join(self.lines[r - 1][c1 - 1 : c2] for r in range(r1, r2 + 1))
        return Field3270(
            id=f"region_{r1}_{c1}_{r2}_{c2}",
            index=0,
            row=r1,
            col=c1,
            end_row=r2,
            end_col=c2,
            start_addr=(r1 - 1) * self.cols + (c1 - 1),
            length=c2 - c1 + 1,
            text=slice_text,
            protected=True,
            numeric=False,
            intensified=False,
            non_display=False,
            mdt=False,
            filled=bool(slice_text.strip()),
            focused=False,
            color="default",
            highlight="none",
        )

    @staticmethod
    def _loose_match(items: list[Any], getter: Any, target: str, *, strict: bool) -> list[Any]:
        t_low = target.casefold()
        exact = [item for item in items if getter(item).casefold() == t_low]
        if exact or strict or not target:
            return exact
        partial = [item for item in items if t_low in getter(item).casefold()]
        return partial or [item for item in items if utils.compare_text(getter(item), target, strict=False)]

    def _locate_pf_key(self, target: str, *, strict: bool) -> list[PFKey]:
        if not target:
            return []
        norm = _normalize_aid(target)
        by_aid = [k for k in self.pf_keys if k.key == norm]
        return by_aid or self._loose_match(list(self.pf_keys), lambda k: k.label, target, strict=strict)

    def _locate_by_value(self, target: str, *, strict: bool) -> list[Field3270]:
        editable = [f for f in self.fields if not f.protected and not f.non_display]
        return self._loose_match(editable, lambda f: f.text.strip(), target, strict=strict)

    def _locate_by_label(self, label: str, *, strict: bool) -> list[Field3270]:
        target_clean = _clean_caption(label).casefold()
        if not target_clean:
            return []
        exact = [f for f in self.fields if f.label and _clean_caption(f.label).casefold() == target_clean]
        if exact or strict:
            return exact
        return [f for f in self.fields if f.label and utils.compare_text(f.label, label, strict=False)]

    def _resolve_xpath_node(self, node: object) -> Optional[Element3270]:
        if not isinstance(node, etree._Element):
            return None
        if node.tag == "key":
            aid, row = node.get("aid"), node.get("row")
            return next((k for k in self.pf_keys if k.key == aid and str(k.row) == row), None)
        if node.tag == "line":
            # An unformatted screen names both a line and its writable field line<N>, so the tag decides.
            return _line_to_field(node, self.cols)
        return self.field_by_id(node.get("id") or "")

    def _locate_by_xpath(self, expr: str) -> list[Element3270]:
        xp = expr[6:].strip() if expr.lower().startswith("xpath=") else expr
        try:
            nodes = self._xml_root().xpath(xp)
        except etree.XPathError as exc:
            raise OpticsError(Code.E0205, message=f"Invalid XPath '{expr}'.", cause=exc) from exc
        if not isinstance(nodes, list):
            return []
        return [f for f in (self._resolve_xpath_node(n) for n in nodes) if f is not None]

    def _locate_by_text(self, query: str, *, strict: bool) -> list[Field3270]:
        if not query:
            return []
        visible = [f for f in self.fields if not f.non_display]
        q_clean = _clean_caption(query).casefold()
        if q_clean:
            exact = [f for f in visible if _clean_caption(f.text).casefold() == q_clean]
            if exact:
                return exact
        if strict:
            return []
        return self._containing(visible, query) or self._locate_in_lines(query) or self._loose_match(
            visible, lambda f: f.text, query, strict=False
        )

    @staticmethod
    def _containing(fields: list[Field3270], query: str) -> list[Field3270]:
        """The fields whose text is ``query``, else those that contain it."""
        q_low = query.casefold()
        return [f for f in fields if f.text.casefold() == q_low] or [f for f in fields if q_low in f.text.casefold()]

    def _locate_in_lines(self, query: str) -> list[Field3270]:
        """The phrase as a region of a screen row, for text that runs across fields; blanks match any run of blanks."""
        words = query.split()
        if not words:
            return []
        phrase = re.compile(r"\s+".join(map(re.escape, words)), re.IGNORECASE)
        return [
            self._region(row, hit.start() + 1, row, hit.end())
            for row, line in enumerate(self.lines, start=1)
            for hit in phrase.finditer(line)
        ]

    def render_bgr(self, cell_w: int = CELL_W, cell_h: int = CELL_H) -> np.ndarray:
        """Render the masked 3270 screen to a BGR image with non-black CRT background."""
        frame = np.full((self.rows * cell_h, self.cols * cell_w, 3), CRT_BG_BGR, dtype=np.uint8)
        for f in self.fields:
            if not f.protected and f.length > 0:
                (x1, _), (x2, y2) = f.bbox(self.cols, cell_w, cell_h)
                cv2.line(frame, (x1 + 1, y2 - 2), (x2 - 2, y2 - 2), _INPUT_LINE_BGR, 1)
        cy1 = (self.cursor_row - 1) * cell_h
        cx1 = (self.cursor_col - 1) * cell_w
        cv2.rectangle(frame, (cx1, cy1 + cell_h - 4), (cx1 + cell_w - 1, cy1 + cell_h - 1), _CURSOR_BGR, -1)
        for idx, ch in enumerate(self.masked_chars):
            if ch == " ":
                continue
            r, c = divmod(idx, self.cols)
            color = _COLOR_BGR.get(self.fg_grid[idx], (64, 240, 64))
            cv2.putText(
                frame,
                ch,
                (c * cell_w + 1, (r + 1) * cell_h - 5),
                cv2.FONT_HERSHEY_PLAIN,
                0.85,
                color,
                1,
                cv2.LINE_AA,
            )
        return frame
