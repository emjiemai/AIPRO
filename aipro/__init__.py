"""AIPRO — the procurement agent (2026-11-24, docs/agent-specs/33-aipro.md).

An uploaded supplier order (Excel) is checked line by line against SAP stock, open purchase orders, open customer
orders, sales and 1C cash: BUY / ADJUST / WAIT / DO NOT ORDER / HOLD, with a calculated quantity, evidence and a
short reason, returned as a six-sheet workbook. A person approves before anything becomes a purchase order.

Pure parts (no I/O, tested in scripts/selfcheck.py): ``models``, ``policy`` (defaults + validation), ``demand``,
``engine``, ``costing``, ``excel_in``, ``excel_out``, ``mapping`` (matching rules). Database and Telegram parts:
``snapshot``, ``store``, ``flow``, ``watch``.

The language model never calculates: every figure comes from this package's code (the spec's rule).
"""

CODE_VERSION = "aipro-1.1.0"
