"""Names from SAP never become formulas (formula injection): every workbook passes through ``as_text``."""

from __future__ import annotations

from typing import Any


def as_text(wb: Any) -> Any:
    """Every cell that would be a formula is kept as plain text — AIPRO never writes real formulas."""
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    return wb
