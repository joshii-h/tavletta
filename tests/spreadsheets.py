"""ODS and XLSX files built with zipfile, as small as the readers allow, and
other data files, for the tests of serial labels."""

from __future__ import annotations

import zipfile


def write(tmp_path, name, data: bytes | str):
    path = tmp_path / name
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def write_zip(tmp_path, name, members: dict[str, bytes | str]):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, data in members.items():
            zf.writestr(member, data)
    return path


ODS_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:calcext="urn:org:documentfoundation:names:experimental:calc:xmlns:calcext:1.0"'
)


def ods_content(*tables: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<office:document-content {ODS_NS} office:version="1.3">'
        f"<office:body><office:spreadsheet>{''.join(tables)}</office:spreadsheet></office:body>"
        "</office:document-content>"
    )


def ods_table(name: str, *rows: str) -> str:
    return f'<table:table table:name="{name}">{"".join(rows)}</table:table>'


def row(*cells: str, repeat: int = 1) -> str:
    attr = f' table:number-rows-repeated="{repeat}"' if repeat > 1 else ""
    return f"<table:table-row{attr}>{''.join(cells)}</table:table-row>"


def text(value: str, repeat: int = 1) -> str:
    attr = f' table:number-columns-repeated="{repeat}"' if repeat > 1 else ""
    return f'<table:table-cell office:value-type="string"{attr}><text:p>{value}</text:p></table:table-cell>'


def empty(repeat: int = 1) -> str:
    attr = f' table:number-columns-repeated="{repeat}"' if repeat > 1 else ""
    return f"<table:table-cell{attr}/>"


def make_ods(tmp_path, *tables: str, content: str | None = None, name="data.ods"):
    return write_zip(
        tmp_path,
        name,
        {
            "mimetype": "application/vnd.oasis.opendocument.spreadsheet",
            "content.xml": content if content is not None else ods_content(*tables),
        },
    )


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def make_xlsx(
    tmp_path,
    *sheets: str,
    names: tuple[str, ...] = (),
    shared: list[str] | None = None,
    styles: str | None = None,
    workbook_pr: str = "",
    targets: tuple[str, ...] = (),
    extra: dict[str, str] | None = None,
    name="data.xlsx",
):
    """sheets: the <sheetData> content of each sheet; shared: <si> contents."""
    names = names or tuple(f"Sheet{i + 1}" for i in range(len(sheets)))
    targets = targets or tuple(f"worksheets/sheet{i + 1}.xml" for i in range(len(sheets)))
    sheet_list = "".join(
        f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names)
    )
    rels = "".join(
        f'<Relationship Id="rId{i + 1}" Type="{REL}/worksheet" Target="{t}"/>'
        for i, t in enumerate(targets)
    )
    members: dict[str, str] = {
        "[Content_Types].xml": "<Types/>",
        "xl/workbook.xml": f'<workbook xmlns="{MAIN}" xmlns:r="{REL}">{workbook_pr}'
        f"<sheets>{sheet_list}</sheets></workbook>",
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{PKG_REL}">{rels}</Relationships>',
    }
    for i, data in enumerate(sheets):
        members[f"xl/worksheets/sheet{i + 1}.xml"] = (
            f'<worksheet xmlns="{MAIN}"><sheetData>{data}</sheetData></worksheet>'
        )
    if shared is not None:
        items = "".join(f"<si>{s}</si>" for s in shared)
        members["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}">{items}</sst>'
    if styles is not None:
        members["xl/styles.xml"] = f'<styleSheet xmlns="{MAIN}">{styles}</styleSheet>'
    members.update(extra or {})
    return write_zip(tmp_path, name, members)


def xrow(*cells: str) -> str:
    return f"<row>{''.join(cells)}</row>"


def inline(ref: str, value: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'


def num(ref: str, value: str, style: int | None = None) -> str:
    s = f' s="{style}"' if style is not None else ""
    return f'<c r="{ref}"{s}><v>{value}</v></c>'


def date_styles(*formats: tuple[int, str]) -> str:
    """cellXfs: 0 = General, 1 = built-in 14, then one xf per custom format."""
    fmts = "".join(f'<numFmt numFmtId="{i}" formatCode="{c}"/>' for i, c in formats)
    xfs = '<xf numFmtId="0"/><xf numFmtId="14"/>' + "".join(
        f'<xf numFmtId="{i}"/>' for i, _ in formats
    )
    return f'<numFmts count="{len(formats)}">{fmts}</numFmts><cellXfs>{xfs}</cellXfs>'
