"""Supplier codes → SAP item codes — pure. Never a guess (spec: «Ask for clarification or use HOLD when mapping is
ambiguous»).

Order: the approved map (``aipro_sku_map``: supplier + its code → SAP code and unit factor), then the SAP item code
itself (case-insensitive), then an exact, unique normalized item name. Anything else is HOLD (unknown / ambiguous).
A unit other than pieces needs its factor in the map — otherwise HOLD (unknown unit), never assumed 1.
"""

from __future__ import annotations

import re

from integrations.procurement.models import Item, Mapping, OrderLine

PIECE_UNITS = {"", "pc", "pcs", "piece", "pieces", "ea", "each", "unit", "units", "шт", "штук", "штука", "дона",
               "dona", "та", "ta", "қт", "pce", "nos", "no"}


def norm_code(code: str) -> str:
    return re.sub(r"\s+", "", str(code or "")).upper()


def name_key(name: str) -> str:
    """Lower case, letters and digits only — the same idea as ``analyst.name_key``."""
    return re.sub(r"[^0-9a-zа-яёўқғҳ]+", "", str(name or "").lower().replace("ё", "е"))


def name_index(items: dict[str, Item]) -> dict[str, str]:
    """name key → item code; '' when two items share the key (ambiguous)."""
    out: dict[str, str] = {}
    for code, item in items.items():
        key = name_key(item.name)
        if len(key) < 4:
            continue
        out[key] = "" if key in out and out[key] != code else code
    return out


def unit_factor(unit: str) -> float | None:
    u = str(unit or "").strip().lower().rstrip(".")
    return 1.0 if u in PIECE_UNITS else None


def map_line(line: OrderLine, items: dict[str, Item], sku_map: dict[tuple[str, str], tuple[str, float]],
             names: dict[str, str], supplier_codes: list[str]) -> Mapping:
    code = norm_code(line.code)
    if not code:
        return Mapping(None, problem="UNKNOWN_SKU")
    for supplier in list(supplier_codes) + ["*"]:
        hit = sku_map.get((supplier, code))
        if hit:
            item_code, factor = hit
            if item_code not in items:
                return Mapping(None, problem="UNKNOWN_SKU")
            return Mapping(item_code, factor=float(factor or 1.0), how="sku_map")
    upper = {norm_code(c): c for c in items}
    found = upper.get(code)
    how = "item_code"
    if found is None:
        key = name_key(line.name)
        if key and key in names:
            if names[key] == "":
                return Mapping(None, problem="AMBIGUOUS_SKU")
            found, how = names[key], "name"
    if found is None:
        return Mapping(None, problem="UNKNOWN_SKU")
    factor = unit_factor(line.unit)
    if factor is None:
        return Mapping(found, how=how, problem="UNKNOWN_UNIT")
    return Mapping(found, factor=factor, how=how)


def map_all(lines: list[OrderLine], items: dict[str, Item], sku_map: dict[tuple[str, str], tuple[str, float]],
            names: dict[str, str], supplier_codes: list[str]) -> dict[int, Mapping]:
    out = {}
    for line in lines:
        m = map_line(line, items, sku_map, names, supplier_codes)
        if m.problem == "UNKNOWN_UNIT":
            line.problems.insert(0, "UNKNOWN_UNIT")
        out[line.row_no] = m
    return out
