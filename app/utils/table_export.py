"""Write an in-memory workbook from an already-authorized, bounded rectangular table."""

from __future__ import annotations

import re
from io import BytesIO


def render_text_workbook(
    title: str, columns: tuple[str, ...], rows: tuple[tuple[str, ...], ...], *, notes: tuple[str, ...] = ()
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = (re.sub(r"[\\/*?:\[\]]", " ", title).strip() or "1C")[:31]
    for index, row in enumerate((columns, *rows), start=1):
        sheet.append(["'" + v if v.startswith(("=", "+", "-", "@", "\t", "\r")) else v for v in row])
        for col in range(1, len(row) + 1):
            cell = sheet.cell(index, col)
            # Explicit types also keep Excel error literals ordinary text.
            cell.data_type = "s"
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"
    for index, column in enumerate(columns, start=1):
        width = max(len(column), max((len(row[index - 1]) for row in rows), default=0))
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = min(max(10, width + 2), 60)
    if notes:
        references = workbook.create_sheet("Источники и ограничения")
        for index, note in enumerate(notes, 1):
            cell = references.cell(index, 1, note)
            cell.data_type = "s"
        references.column_dimensions["A"].width = 70
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
