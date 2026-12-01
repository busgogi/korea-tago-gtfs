"""
xlsx.py — a tiny read-only .xlsx reader (standard library only).

Enough to read the authority bus-timetable spreadsheets some cities publish on
data.go.kr (one sheet per route). Returns {sheet_name: [[cell, ...], ...]}; cells
are strings, except that a bare number is returned as its text. Shared-string and
inline-string cells are resolved; formulas and styles are ignored.
"""

import re
import xml.etree.ElementTree as ET
import zipfile

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _col(ref):
    """Spreadsheet cell ref ("B7") -> zero-based column index."""
    letters = re.match(r"[A-Z]+", ref).group(0)
    c = 0
    for ch in letters:
        c = c * 26 + (ord(ch) - 64)
    return c - 1


def _text(node):
    return "".join(t.text or "" for t in node.iter(_NS + "t"))


def load(path):
    """Read every worksheet of an .xlsx file into {sheet_name: rows}."""
    z = zipfile.ZipFile(path)
    names = z.namelist()

    shared = []
    if "xl/sharedStrings.xml" in names:
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
            shared.append(_text(si))

    rels = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rels = dict(
            re.findall(
                r'Id="(rId\d+)"[^>]*Target="([^"]*)"', z.read("xl/_rels/workbook.xml.rels").decode()
            )
        )

    out = {}
    wb = z.read("xl/workbook.xml").decode()
    for name, rid in re.findall(r'<sheet[^>]*name="([^"]*)"[^>]*r:id="(rId\d+)"', wb):
        target = rels.get(rid, "")
        path_i = target if target.startswith("xl/") else "xl/" + target.lstrip("/")
        if path_i not in names:
            continue
        rows = []
        for row in ET.fromstring(z.read(path_i)).iter(_NS + "row"):
            cells, width = {}, -1
            for c in row.findall(_NS + "c"):
                i = _col(c.get("r"))
                v = c.find(_NS + "v")
                if c.get("t") == "s" and v is not None:
                    val = shared[int(v.text)]
                elif c.get("t") in ("inlineStr", "str"):
                    inline = c.find(_NS + "is")
                    val = _text(inline) if inline is not None else (v.text if v is not None else "")
                else:
                    val = v.text if v is not None else ""
                cells[i] = val or ""
                width = max(width, i)
            rows.append([cells.get(i, "") for i in range(width + 1)])
        out[name] = rows
    return out
