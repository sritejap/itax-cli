"""Pure-stdlib XLSX reader using zipfile and xml.etree.ElementTree."""

import datetime
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Set


EXCEL_EPOCH = datetime.date(1899, 12, 30)

# Standard Excel built-in date format IDs
BUILTIN_DATE_FMT_IDS: Set[int] = {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _col_ref_to_index(cell_ref: str) -> int:
    """Convert Excel cell ref like 'AB12' -> 0-based column index."""
    col = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return max(0, col - 1)


def _excel_serial_to_iso(serial: float) -> str:
    days = int(round(serial))
    d = EXCEL_EPOCH + datetime.timedelta(days=days)
    return d.isoformat()


def _is_date_format_code(fmt_code: str) -> bool:
    s = fmt_code.lower()
    # Ignore currency/text sections inside brackets like [$USD]
    cleaned = []
    in_bracket = False
    for ch in s:
        if ch == "[":
            in_bracket = True
        elif ch == "]":
            in_bracket = False
        elif not in_bracket:
            cleaned.append(ch)
    s_clean = "".join(cleaned)
    return any(tok in s_clean for tok in ("yyyy", "yy", "mm", "dd"))


def _parse_date_style_indices(zf: zipfile.ZipFile) -> Set[int]:
    """Return 0-based cell style indices (s attribute) that represent date formats."""
    date_styles: Set[int] = set()
    if "xl/styles.xml" not in zf.namelist():
        return date_styles
    try:
        root = ET.fromstring(zf.read("xl/styles.xml"))
    except Exception:
        return date_styles

    custom_date_fmts: Set[int] = set(BUILTIN_DATE_FMT_IDS)
    for elem in root.iter():
        if _strip_ns(elem.tag) == "numFmt":
            try:
                fmt_id = int(elem.attrib.get("numFmtId", "-1"))
            except ValueError:
                continue
            code = elem.attrib.get("formatCode", "")
            if _is_date_format_code(code):
                custom_date_fmts.add(fmt_id)

    for elem in root.iter():
        if _strip_ns(elem.tag) == "cellXfs":
            idx = 0
            for xf in elem:
                if _strip_ns(xf.tag) == "xf":
                    try:
                        num_fmt_id = int(xf.attrib.get("numFmtId", "-1"))
                    except ValueError:
                        num_fmt_id = -1
                    if num_fmt_id in custom_date_fmts:
                        date_styles.add(idx)
                    idx += 1
            break
    return date_styles


def _parse_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: List[str] = []
    for si in root:
        if _strip_ns(si.tag) != "si":
            continue
        parts: List[str] = []
        for node in si.iter():
            if _strip_ns(node.tag) == "t" and node.text is not None:
                parts.append(node.text)
        strings.append("".join(parts))
    return strings


def _workbook_sheets(zf: zipfile.ZipFile) -> List[tuple]:
    """Return list of (sheet_name, zip_member_path)."""
    namelist = set(zf.namelist())
    if "xl/workbook.xml" not in namelist:
        sheet_paths = sorted(p for p in namelist if p.startswith("xl/worksheets/sheet") and p.endswith(".xml"))
        return [(Path(p).stem, p) for p in sheet_paths]

    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels: Dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in namelist:
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels_root:
            if _strip_ns(rel.tag) == "Relationship":
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    if target.startswith("/"):
                        norm = target.lstrip("/")
                    else:
                        norm = posixpath.normpath(posixpath.join("xl", target))
                    rels[rid] = norm

    sheets: List[tuple] = []
    for elem in wb_root.iter():
        if _strip_ns(elem.tag) == "sheet":
            name = elem.attrib.get("name", f"Sheet{len(sheets)+1}")
            rid = None
            for k, v in elem.attrib.items():
                if k == "id" or k.endswith("}id"):
                    rid = v
                    break
            target = rels.get(rid or "")
            if target and target in namelist:
                sheets.append((name, target))
            else:
                # Fallback by index
                idx = len(sheets) + 1
                candidate = f"xl/worksheets/sheet{idx}.xml"
                if candidate in namelist:
                    sheets.append((name, candidate))
    return sheets


def read_xlsx_sheets(path_str: str) -> Dict[str, List[List[str]]]:
    """Read an .xlsx file into {sheet_name: [[cell_str, ...], ...]} without external packages."""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"XLSX file not found: {path}")

    sheets_out: Dict[str, List[List[str]]] = {}
    with zipfile.ZipFile(path, "r") as zf:
        shared = _parse_shared_strings(zf)
        date_styles = _parse_date_style_indices(zf)
        for sheet_name, member_path in _workbook_sheets(zf):
            root = ET.fromstring(zf.read(member_path))
            rows: List[List[str]] = []
            for row_elem in root.iter():
                if _strip_ns(row_elem.tag) != "row":
                    continue
                row_dict: Dict[int, str] = {}
                max_col = -1
                seq_col = 0
                for c_elem in row_elem:
                    if _strip_ns(c_elem.tag) != "c":
                        continue
                    ref = c_elem.attrib.get("r", "")
                    col_idx = _col_ref_to_index(ref) if ref else seq_col
                    seq_col = col_idx + 1
                    max_col = max(max_col, col_idx)

                    cell_type = c_elem.attrib.get("t", "")
                    style_str = c_elem.attrib.get("s", "")
                    style_idx = int(style_str) if style_str.isdigit() else -1

                    val_str = ""
                    if cell_type == "inlineStr":
                        parts = [n.text for n in c_elem.iter() if _strip_ns(n.tag) == "t" and n.text is not None]
                        val_str = "".join(parts)
                    else:
                        v_node = None
                        for child in c_elem:
                            if _strip_ns(child.tag) == "v":
                                v_node = child
                                break
                        raw = (v_node.text or "") if v_node is not None else ""
                        if cell_type == "s" and raw.isdigit():
                            idx = int(raw)
                            val_str = shared[idx] if 0 <= idx < len(shared) else raw
                        elif cell_type == "b":
                            val_str = "TRUE" if raw == "1" else "FALSE"
                        elif raw and style_idx in date_styles and cell_type in ("", "n"):
                            try:
                                num = float(raw)
                                if 20000 <= num <= 80000:
                                    val_str = _excel_serial_to_iso(num)
                                else:
                                    val_str = raw
                            except ValueError:
                                val_str = raw
                        else:
                            val_str = raw

                    row_dict[col_idx] = val_str.strip()

                if max_col >= 0:
                    row_list = [row_dict.get(i, "") for i in range(max_col + 1)]
                    if any(cell != "" for cell in row_list):
                        rows.append(row_list)
            sheets_out[sheet_name] = rows
    return sheets_out
