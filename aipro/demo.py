"""AIPRO DEMO: made-up shop data in place of mgmg-db, to show the agent working without any company data.

Everything here is invented and named «ДЕМО» / «DEMO»: products, suppliers, customers, stock, 90 days of sales, open
orders and debts. It is shaped so a short demo shows each kind of decision — a shortage before the next delivery, a
customer order in the wrong warehouse (transfer), stock that covers the need (WAIT), dead stock (DO NOT ORDER), an
unknown code (HOLD), a late purchase order (ask for earlier delivery), an overdue customer and an overdue bill.

``install(today)`` swaps the mgmg-db reads (``aipro.mgmg``) for this data; ``people`` decides who the demo treats as the
Director. Used only by ``scripts/demo_bot.py``; the real service never imports it.
"""

from __future__ import annotations

import io
import random
from datetime import date, datetime, timedelta, timezone
from typing import Any

from aipro.config import DIRECTOR_ROLE

WAREHOUSES = [{"WhsCode": "01", "WhsName": "ДЕМО шоурум"}, {"WhsCode": "02", "WhsName": "ДЕМО марказий омбор"},
              {"WhsCode": "99", "WhsName": "ДЕМО брак"}]
SUPPLIERS = {"V-DEMO1": "DEMO Watches LLC", "V-DEMO2": "DEMO Laundry Equipment", "V-DEMO3": "DEMO Chemicals"}
CUSTOMERS = {"C-DEMO1": "DEMO Hotel", "C-DEMO2": "DEMO Fitness Club"}
# code, name, group, supplier, cost $, sell $, units sold a day, stock {whs: qty}
ITEMS = [
    ("W01", "ДЕМО соат A1", "ДЕМО соатлар", "V-DEMO1", 95, 160, 1.2, {"01": 3, "02": 20, "99": 2}),
    ("W02", "ДЕМО соат A2 Pro", "ДЕМО соатлар", "V-DEMO1", 140, 230, 0.8, {"01": 2, "02": 2}),
    ("W03", "ДЕМО соат A3 Lite", "ДЕМО соатлар", "V-DEMO1", 60, 99, 0.0, {"02": 120}),
    ("W04", "ДЕМО соат S7", "ДЕМО соатлар", "V-DEMO1", 110, 185, 2.5, {"01": 10, "02": 20}),
    ("W05", "ДЕМО тасма 22 мм", "ДЕМО соатлар", "V-DEMO1", 8, 19, 1.5, {"01": 10}),
    ("L01", "ДЕМО кир ювиш машинаси 20 кг", "ДЕМО кир ювиш", "V-DEMO2", 2400, 3600, 0.05, {"02": 1}),
    ("L02", "ДЕМО қуритиш машинаси 15 кг", "ДЕМО кир ювиш", "V-DEMO2", 1900, 2900, 0.04, {"02": 2}),
    ("L03", "ДЕМО насос (эҳтиёт қисм)", "ДЕМО кир ювиш", "V-DEMO2", 85, 150, 0.08, {}),
    ("C01", "ДЕМО кир ювиш кукуни 10 кг", "ДЕМО кимё", "V-DEMO3", 12, 21, 4.0, {"02": 60}),
    ("C02", "ДЕМО юмшатгич 5 л", "ДЕМО кимё", "V-DEMO3", 7, 13, 2.0, {"02": 100}),
]
# Shares of each item's sales by warehouse (the shop sells watches; laundry and chemicals go from the central one).
SPLIT = {"ДЕМО соатлар": {"01": 0.7, "02": 0.3}}


class Data:
    """One consistent made-up world as of ``today`` (the same every run of a day)."""

    def __init__(self, today: date) -> None:
        rng = random.Random(7)
        self.today = today
        self.now = datetime.now(timezone.utc)
        self.kinds: dict[str, list[dict[str, Any]]] = {k: [] for k in (
            "products", "stock_items", "item_sales_90d", "po_open", "so_open_lines", "warehouses", "sales_lines",
            "sales", "ap_open")}
        self.kinds["warehouses"] = list(WAREHOUSES)
        self.history: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []
        entry = 1000
        for code, name, group, sup, cost, sell, rate, stock in ITEMS:
            self.kinds["products"].append({
                "ItemCode": code, "ItemName": name, "ItmsGrpNam": group, "AvgPrice": cost, "LastPurPrc": cost,
                "LastPurDat": str(today - timedelta(days=400 if code == "W03" else 35)), "InvntItem": "Y",
                "PrchseItem": "Y", "frozenFor": "N"})
            for whs, qty in stock.items():
                self.kinds["stock_items"].append({"ItemCode": code, "WhsCode": whs, "OnHand": qty, "AvgPrice": cost})
            split = SPLIT.get(group, {"02": 1.0})
            daily = []
            for d in range(90, 0, -1):  # 90 days ago … yesterday
                out_of_stock = code == "W02" and 60 <= d <= 70
                qty = 0 if out_of_stock else sum(1 for _ in range(6) if rng.random() < rate / 6)
                daily.append((today - timedelta(days=d), qty, out_of_stock))
            for whs, share in split.items():
                sold = round(sum(q for _d, q, _o in daily) * share)
                if sold:
                    self.kinds["item_sales_90d"].append({"ItemCode": code, "WhsCode": whs, "Quantity": sold,
                                                         "LineTotal": sold * sell})
            for day, qty, out_of_stock in daily:
                self.history.append({"day": day, "item_code": code, "whs_code": "02", "whs_name": WAREHOUSES[1]["WhsName"],
                                     "on_hand": 0 if out_of_stock else max(sum(stock.values()), 2)})
                if qty and (today - day).days <= 14:
                    entry += 1
                    self.kinds["sales"].append({"ObjType": "13", "DocEntry": entry, "DocDate": str(day),
                                                "CardCode": "C-RETAIL", "CardName": "DEMO retail"})
                    self.kinds["sales_lines"].append({"ObjType": "13", "DocEntry": entry, "LineNum": 0, "ItemCode": code,
                                                      "Quantity": qty, "DocDate": str(day),
                                                      "WhsCode": next(iter(split))})
            self.receipts.append({"item_code": code, "card_code": sup, "card_name": SUPPLIERS[sup],
                                  "last": today - timedelta(days=400 if code == "W03" else 35)})

        def po(doc: int, code: str, qty: int, sup: str, ordered: int, due: int, price: float) -> None:
            self.kinds["po_open"].append({"DocEntry": doc, "LineNum": 0, "ItemCode": code, "Quantity": qty,
                                          "OpenQty": qty, "CardCode": sup, "CardName": SUPPLIERS[sup],
                                          "DocDate": str(today - timedelta(days=ordered)),
                                          "ShipDate": str(today + timedelta(days=due)), "Price": price,
                                          "Currency": "USD", "LineStatus": "O", "WhsCode": "02"})

        po(501, "W01", 30, "V-DEMO1", 10, 35, 95)   # arrives after the shop runs out → transfer + earlier delivery
        po(502, "W04", 180, "V-DEMO1", 35, 10, 110)  # covers the coming weeks → WAIT
        po(503, "C01", 200, "V-DEMO3", 20, 25, 12)  # after the powder runs out → ask for earlier delivery
        po(504, "L01", 1, "V-DEMO2", 30, 60, 2400)

        def so(doc: int, code: str, qty: int, cust: str, due: int, whs: str) -> None:
            self.kinds["so_open_lines"].append({"DocEntry": doc, "LineNum": 0, "ItemCode": code, "Quantity": qty,
                                                "OpenQty": qty, "CardCode": cust, "CardName": CUSTOMERS[cust],
                                                "DocDate": str(today - timedelta(days=3)),
                                                "ShipDate": str(today + timedelta(days=due)), "WhsCode": whs,
                                                "LineStatus": "O"})

        so(701, "W01", 8, "C-DEMO2", 5, "01")    # ordered from the shop, stock is in the central warehouse
        so(702, "L01", 3, "C-DEMO1", 50, "02")   # a hotel project
        so(703, "C01", 40, "C-DEMO1", 7, "02")
        self.kinds["ap_open"] = [{"DocEntry": 801, "CardCode": "V-DEMO3", "DocTotal": 1200, "PaidToDate": 0,
                                  "DocDueDate": str(today - timedelta(days=10))},
                                 {"DocEntry": 802, "CardCode": "V-DEMO1", "DocTotal": 5600, "PaidToDate": 0,
                                  "DocDueDate": str(today + timedelta(days=20))}]
        self.ar = [{"card_code": "C-DEMO1", "card_name": CUSTOMERS["C-DEMO1"], "currency": "USD", "days_overdue": 45,
                    "balance": 5000.0, "captured_at": self.now},
                   {"card_code": "C-DEMO2", "card_name": CUSTOMERS["C-DEMO2"], "currency": "USD", "days_overdue": 0,
                    "balance": 900.0, "captured_at": self.now}]


async def order_file() -> bytes:
    """A sample supplier order to send back to the demo bot (after /xarid). W02 asks exactly what AIPRO will find
    it needs, so the demo shows all five decisions: BUY, ADJUST, WAIT, DO NOT ORDER and HOLD."""
    from openpyxl import Workbook

    from aipro import engine, policy, snapshot

    exact = 20
    try:
        snap = await snapshot.load(None, with_cash=False)
        pol = await policy.load()
        item = snap.items["W02"]
        moq, pack = pol.rules("W02", sorted(item.suppliers))
        exact = int(engine.round_order(engine.plan_item(item, snap, pol, item.abc or "A").raw_need, moq, pack)) or exact
    except Exception:  # noqa: BLE001 — the demo still runs with the plain sample
        pass
    wb = Workbook()
    ws = wb.active
    ws.title = "Order"
    ws.append(["DEMO Watches LLC — буюртма (ДЕМО)"])
    ws.append([])
    ws.append(["№", "Артикул", "Наименование", "Количество", "Цена", "Валюта"])
    for row in ([1, "W01", "ДЕМО соат A1", 50, 95, "USD"], [2, "W02", "ДЕМО соат A2 Pro", exact, 140, "USD"],
                [3, "W03", "ДЕМО соат A3 Lite", 30, 60, "USD"], [4, "W04", "ДЕМО соат S7", 40, 110, "USD"],
                [5, "W05", "ДЕМО тасма 22 мм", 100, 8, "USD"], [6, "W99-NEW", "ДЕМО соат (янги модель)", 10, 50, "USD"]):
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class People:
    """Everyone who opens the demo bot is its Director (the data is made up); the newest one first."""

    def __init__(self) -> None:
        self.chats: list[int] = []

    def touch(self, chat: int) -> None:
        if chat in self.chats:
            self.chats.remove(chat)
        self.chats.insert(0, chat)


people = People()


def install(today: date) -> Data:
    """Points AIPRO's mgmg-db reads at the made-up data. Returns it (for checks)."""
    from aipro import mgmg

    data = Data(today)

    async def sap_latest(tool: str):
        if tool not in mgmg.TOOLS:
            raise ValueError(f"not an AIPRO SAP kind: {tool}")
        return list(data.kinds.get(tool, [])), data.now

    async def latest_push():
        return data.now

    async def push_audit():
        return [(k, {"complete": True}) for k in ("stock_items", "products", "item_sales_90d", "po_open",
                                                   "so_open_lines")]

    async def stock_history(since: date, until: date):
        return [h for h in data.history if since <= h["day"] < until]

    async def stock_history_last():
        return today - timedelta(days=1)

    async def receipts():
        return list(data.receipts)

    async def ar_open():
        return list(data.ar), data.now

    async def person(telegram_user_id: int):
        return {"telegram_user_id": telegram_user_id, "role": DIRECTOR_ROLE, "status": "active"}

    async def directors():
        return list(people.chats)

    async def probe():
        return "demo data"

    for name, fn in (("sap_latest", sap_latest), ("latest_push", latest_push), ("push_audit", push_audit),
                     ("stock_history", stock_history), ("stock_history_last", stock_history_last),
                     ("receipts", receipts), ("ar_open", ar_open), ("person", person), ("directors", directors),
                     ("probe", probe)):
        setattr(mgmg, name, fn)
    return data
