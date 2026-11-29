from __future__ import annotations

import os
from pathlib import Path
import tempfile

EXCEL_MAX_COLUMNS = 16384


def generate_shahmatka_xlsx(start_num: int, max_num: int, rows: int, destination: str | Path) -> Path:
    """Generate the printable number grid without depending on Qt.

    openpyxl is imported lazily so opening the main application does not pay
    the import-time cost unless the user actually generates a Shahmatka.
    """
    start_num = int(start_num)
    max_num = int(max_num)
    rows = int(rows)
    if start_num > max_num:
        raise ValueError("Начальное число не может быть больше конечного.")
    if rows < 1:
        raise ValueError("Количество строк должно быть положительным.")

    total_nums = max_num - start_num + 1
    cols = (total_nums + rows - 1) // rows
    if cols * 2 > EXCEL_MAX_COLUMNS:
        raise ValueError(
            f"Превышен предел столбцов Excel ({cols * 2} > {EXCEL_MAX_COLUMNS}). "
            "Увеличьте количество строк в столбце или уменьшите диапазон чисел."
        )

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Side
    from openpyxl.worksheet.pagebreak import Break

    destination = Path(destination)
    if destination.suffix.lower() != ".xlsx":
        destination = Path(str(destination) + ".xlsx")
    destination.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Шахматка"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_margins.left = 0.5
    ws.page_margins.right = 0.5
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5

    thin_border = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"), bottom=Side(style="thin"),
    )
    centered = Alignment(horizontal="center", vertical="center")
    for row_index in range(rows):
        for col_index in range(cols):
            value = start_num + col_index * rows + row_index
            number_cell = ws.cell(row=row_index + 1, column=col_index * 2 + 1)
            empty_cell = ws.cell(row=row_index + 1, column=col_index * 2 + 2)
            if value <= max_num:
                number_cell.value = value
            number_cell.border = thin_border
            number_cell.alignment = centered
            empty_cell.border = thin_border
            empty_cell.alignment = centered

    for col_index in range(cols):
        number_letter = ws.cell(row=1, column=col_index * 2 + 1).column_letter
        empty_letter = ws.cell(row=1, column=col_index * 2 + 2).column_letter
        ws.column_dimensions[number_letter].width = 8
        ws.column_dimensions[empty_letter].width = 12
        if (col_index + 1) % 6 == 0 and col_index != cols - 1:
            ws.col_breaks.append(Break(id=(col_index * 2 + 2)))

    fd, tmp_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.stem}_",
        suffix=".xlsx.tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        os.replace(tmp_path, destination)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        wb.close()
    return destination
