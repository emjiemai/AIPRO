"""The uploaded order workbook → OrderLines — pure (bytes in, lines out).

Safety (acceptance test 8): only .xlsx (a zip with no ``vbaProject.bin``); macro workbooks (.xlsm / .xlsb / .xls)
refused; at most ``MAX_BYTES`` and ``MAX_ROWS``; read with ``data_only`` so no formula is ever evaluated (a cached
value is read as a value, nothing else). Original rows and requested quantities are kept as written.

Headers are found by name (English, Russian, Uzbek Cyrillic and Latin), on any of the first sheets' first rows — never
by column position. An ambiguous file (no code or no quantity column) is refused with a plain message, never guessed.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from integrations.procurement.models import OrderLine

MAX_BYTES = 5_000_000
MAX_ROWS = 2000
HEADER_SCAN_ROWS = 30


class OrderFileError(Exception):
    """A file AIPRO won't read; ``text`` is what the person is told (Uzbek Cyrillic)."""

    def __init__(self, code: str, text: str):
        super().__init__(code)
        self.code = code
        self.text = text


SYNONYMS: dict[str, tuple[str, ...]] = {
    "line_id": ("line id", "line", "line no", "№", "no", "n", "#", "№ пп", "пп", "позиция", "қатор", "qator", "pos"),
    "code": ("sku", "item code", "itemcode", "code", "артикул", "код", "код товара", "part number", "part no", "pn",
             "p n", "mpn", "supplier code", "material", "material no", "product code", "model", "модель", "kod",
             "товар коди", "sap code", "sap код"),
    "name": ("description", "name", "item name", "product name", "наименование", "товар", "product", "item",
             "номи", "номенклатура", "mahsulot", "nomi", "описание"),
    "qty": ("qty", "quantity", "order qty", "количество", "кол во", "колво", "кол-во", "miqdor", "миқдор", "миқдори",
            "сони", "soni", "pcs", "q ty"),
    "unit": ("unit", "uom", "unit of measure", "ед", "ед изм", "единица", "единица измерения", "бирлик", "birlik",
             "ўлчов бирлиги"),
    "price": ("price", "unit price", "net price", "цена", "цена за ед", "цена за единицу", "нарх", "narx",
              "бирлик нархи"),
    "currency": ("currency", "валюта", "cur", "ccy", "valyuta"),
    "required_date": ("required date", "delivery date", "date required", "need by", "eta", "дата поставки",
                      "срок поставки", "срок", "дата", "сана", "sana", "етказиш санаси"),
    "ref": ("customer", "project", "customer ref", "project ref", "customer project", "заказчик", "проект",
            "клиент", "мижоз", "лойиҳа", "order ref", "sales order", "mijoz"),
    "incoterm": ("incoterm", "incoterms", "условия поставки", "базис поставки", "базис"),
    "payment_terms": ("payment terms", "terms", "условия оплаты", "оплата", "тўлов шарти", "tolov sharti"),
    "discount": ("discount", "скидка", "чегирма", "discount %", "скидка %"),
}
REQUIRED = ("code", "qty")
CURRENCIES = {"USD": "USD", "$": "USD", "US$": "USD", "ДОЛЛАР": "USD", "DOLLAR": "USD", "UZS": "UZS", "СУМ": "UZS",
              "СЎМ": "UZS", "SOM": "UZS", "SO'M": "UZS", "SUM": "UZS", "EUR": "EUR", "€": "EUR", "ЕВРО": "EUR",
              "RUB": "RUB", "РУБ": "RUB", "₽": "RUB", "CNY": "CNY", "RMB": "CNY", "ЮАНЬ": "CNY", "¥": "CNY"}
TOTAL_WORDS = ("итого", "всего", "total", "жами", "jami", "subtotal")


def norm_header(value: Any) -> str:
    text = str(value or "").strip().lower().replace("ё", "е")
    text = re.sub(r"[\s_\-./:()\[\]]+", " ", text)
    return text.strip()


@dataclass
class ParsedOrder:
    lines: list[OrderLine]
    sheet: str
    header_row: int
    columns: dict[str, str]  # field → header as written
    file_hash: str
    has_currency: bool
    warnings: list[str] = field(default_factory=list)


def check_file(content: bytes, filename: str) -> None:
    name = (filename or "").lower()
    if name.endswith((".xlsm", ".xlsb", ".xltm")):
        raise OrderFileError("MACRO_FILE", "Макросли файл қабул қилинмайди — буюртмани оддий .xlsx қилиб сақлаб юборинг.")
    if name.endswith(".xls"):
        raise OrderFileError("OLD_FORMAT", "Эски .xls формат — Excelда «Сохранить как → .xlsx» қилиб юборинг.")
    if not name.endswith(".xlsx"):
        raise OrderFileError("NOT_XLSX", "Буюртма Excel (.xlsx) файл бўлиши керак.")
    if len(content) > MAX_BYTES:
        raise OrderFileError("TOO_BIG", "Файл жуда катта (5 МБ дан ортиқ).")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names = z.namelist()
    except zipfile.BadZipFile as exc:
        raise OrderFileError("NOT_XLSX", "Файл очилмади — бу ҳақиқий .xlsx эмас.") from exc
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise OrderFileError("MACRO_FILE", "Файлда макрос бор — қабул қилинмайди. Макроссиз .xlsx юборинг.")
    if "[Content_Types].xml" not in names:
        raise OrderFileError("NOT_XLSX", "Файл очилмади — бу ҳақиқий .xlsx эмас.")


def _match_columns(cells: list[Any]) -> dict[str, int]:
    """Header cells → {field: column index}; exact synonyms first, then «starts with»."""
    normalized = [norm_header(c) for c in cells]
    found: dict[str, int] = {}
    taken: set[int] = set()
    for exact in (True, False):
        for fld, words in SYNONYMS.items():
            if fld in found:
                continue
            for idx, text in enumerate(normalized):
                if idx in taken or not text:
                    continue
                hit = text in words if exact else any(
                    len(w) >= 3 and (text.startswith(w + " ") or text.endswith(" " + w)) for w in words)
                if hit:
                    found[fld] = idx
                    taken.add(idx)
                    break
    return found


def parse_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d,.\-]", "", str(value).replace(" ", " ").replace(" ", ""))
    if not text or text in ("-", ".", ","):
        return None
    if "," in text and "." in text:
        text = text.replace(",", "") if text.rfind(".") > text.rfind(",") else text.replace(".", "").replace(",", ".")
    elif "," in text:
        whole, _, tail = text.rpartition(",")
        text = f"{whole.replace(',', '')}.{tail}" if len(tail) != 3 else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", text)
        if m:
            year = int(m[3])
            return date(year + 2000 if year < 100 else year, int(m[2]), int(m[1]))
    except ValueError:
        return None
    return None


def norm_currency(value: Any) -> str:
    text = str(value or "").strip().upper().replace(".", "")
    return CURRENCIES.get(text, text if re.fullmatch(r"[A-Z]{3}", text) else "")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return re.sub(r"\s+", " ", str(value)).strip()


def parse(content: bytes, filename: str) -> ParsedOrder:
    check_file(content, filename)
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 — any reader failure is the person's file, told plainly
        raise OrderFileError("UNREADABLE", "Файл ўқилмади — Excelда очиб, қайта сақлаб юборинг.") from exc
    try:
        best: tuple[int, str, int, dict[str, int], list[list[Any]]] | None = None
        for ws in wb.worksheets[:5]:
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > MAX_ROWS + HEADER_SCAN_ROWS:
                    break
            for idx, row in enumerate(rows[:HEADER_SCAN_ROWS]):
                cols = _match_columns(row)
                if all(f in cols for f in REQUIRED):
                    score = len(cols)
                    if best is None or score > best[0]:
                        best = (score, ws.title, idx, cols, rows)
        if best is None:
            raise OrderFileError(
                "NO_HEADER", "Жадвал сарлавҳаси топилмади: камида «SKU / Артикул / Код» ва «Qty / Количество / Миқдор» "
                             "устунлари бўлсин.")
        _score, sheet, header_idx, cols, rows = best
        header = rows[header_idx]
        lines: list[OrderLine] = []
        warnings: list[str] = []
        for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
            if len(lines) >= MAX_ROWS:
                warnings.append(f"{MAX_ROWS} қатордан кейингилари ўқилмади")
                break

            def cell(fld: str, row: list[Any] = row) -> Any:
                i = cols.get(fld)
                return row[i] if i is not None and i < len(row) else None

            if all(v in (None, "") for v in row):
                continue
            code, name = _text(cell("code")), _text(cell("name"))
            raw_qty = cell("qty")
            if not code and (any(w in name.lower() for w in TOTAL_WORDS) or
                             any(isinstance(v, str) and v.strip().lower() in TOTAL_WORDS for v in row)):
                continue  # a totals row
            if not code and raw_qty in (None, ""):
                continue
            qty = parse_number(raw_qty)
            problems = []
            if not code:
                problems.append("UNKNOWN_SKU")
            if qty is None or qty <= 0:
                problems.append("BAD_QTY")
            raw = {norm_header(header[i]) or f"col{i + 1}": _text(v) for i, v in enumerate(row)
                   if i < len(header) and v not in (None, "")}
            lines.append(OrderLine(
                row_no=offset, line_id=_text(cell("line_id")) or str(offset), code=code, name=name, qty=qty,
                unit=_text(cell("unit")), price=parse_number(cell("price")), currency=norm_currency(cell("currency")),
                required_date=parse_date(cell("required_date")), ref=_text(cell("ref")),
                incoterm=_text(cell("incoterm")), payment_terms=_text(cell("payment_terms")),
                discount=parse_number(cell("discount")), raw=raw, problems=problems,
            ))
        if not lines:
            raise OrderFileError("NO_ROWS", "Жадвалда буюртма қатори топилмади.")
        return ParsedOrder(
            lines=lines, sheet=sheet, header_row=header_idx + 1,
            columns={f: _text(header[i]) for f, i in cols.items()},
            file_hash=hashlib.sha256(content).hexdigest(), has_currency="currency" in cols, warnings=warnings,
        )
    finally:
        wb.close()
