"""Controlled draft purchase orders (spec «Approve: … Only then may a controlled draft PO be created»; stage 3).

Two ways, both only from a recorded approval:
  * **The PO file** — always: after ✅ the Director gets ``AIPRO_PO_<supplier>_<date>.xlsx``, the approved lines as
    SAP would take them (CardCode, ItemCode, quantity, unit price USD, due date), to enter by hand. Nothing leaves
    AIPRO.
  * **A draft in SAP** — NOT CONNECTED: needs the owner's decision #5 (an SAP write path agreed with the gateway
    owner). With ``AIPRO_DRAFT_PO_ENABLED=true`` and the Service Layer settings, the approval message gets
    «📝 SAP'да PO лойиҳаси»: AIPRO runs the analysis again on fresh data, checks every line is inside the approval
    (``store.approval_covers`` — another item, a larger quantity, a higher price or other terms need a new approval),
    and posts ONE draft (``Drafts``, DocObjectCode oPurchaseOrders) — never a real PO. One per approval
    (``aipro_po_drafts``, run id = key); a retry first looks in SAP for a draft carrying the run id, so a lost answer
    never makes a second draft (acceptance test 7).
"""

from __future__ import annotations

import io
import uuid
from datetime import date
from typing import Any

import httpx

from aipro.config import settings
from aipro.log import setup_logging

log = setup_logging("aipro-po")
TAG = "AIPRO run"


class DraftError(RuntimeError):
    """The draft can't be made; ``text`` is what the Director is told."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


def enabled() -> bool:
    return bool(settings.aipro_draft_po_enabled and settings.sap_sl_url and settings.sap_sl_company
                and settings.sap_sl_user and settings.sap_sl_password.get_secret_value())


def payload(run_id: str, card_code: str, lines: list[dict[str, Any]], due: date | None) -> dict[str, Any]:
    """The Service Layer body of one draft PO from approved lines. Pure."""
    if not card_code:
        raise DraftError("SAP'даги етказиб берувчи коди йўқ — етказиб берувчини SAP рўйхатидан танланг")
    if not lines:
        raise DraftError("Тасдиқда харид қатори йўқ")
    body: dict[str, Any] = {
        "DocObjectCode": "oPurchaseOrders", "CardCode": card_code, "Comments": f"{TAG} {run_id}"[:254],
        "DocumentLines": [{"ItemCode": l["item_code"], "Quantity": float(l["qty"]),
                           "UnitPrice": float(l["unit_price_usd"] or 0), "Currency": settings.sap_po_currency}
                          for l in lines],
    }
    if due:
        body["DocDueDate"] = due.isoformat()
    return body


def po_file(run: dict[str, Any], lines: list[dict[str, Any]]) -> bytes:
    """The approved lines as a workbook to enter by hand. Pure."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from aipro.excel import as_text

    wb = Workbook()
    ws = wb.active
    ws.title = "PO"
    ws.append(["Етказиб берувчи (CardCode)", (run.get("supplier_codes") or [""])[0], run.get("supplier") or ""])
    ws.append(["Компания", run.get("company") or ""])
    ws.append(["AIPRO таҳлили", str(run.get("id"))])
    ws.append([])
    ws.append(["SAP товар коди", "Миқдор", "Нарх USD / бирлик", "Жами USD", "Тўлов шарти", "Incoterm"])
    for l in lines:
        price = float(l.get("unit_price_usd") or 0)
        ws.append([l["item_code"], float(l["qty"]), price, round(price * float(l["qty"]), 2),
                   l.get("payment_terms") or "", l.get("incoterm") or ""])
    for c in ws[5]:
        c.font = Font(bold=True)
    ws.column_dimensions["A"].width = 28
    buf = io.BytesIO()
    as_text(wb).save(buf)
    return buf.getvalue()


async def _session(client: httpx.AsyncClient) -> None:
    r = await client.post("Login", json={"CompanyDB": settings.sap_sl_company, "UserName": settings.sap_sl_user,
                                          "Password": settings.sap_sl_password.get_secret_value()})
    if r.status_code >= 400:
        raise DraftError(f"SAP Service Layer'га кириб бўлмади (HTTP {r.status_code})")


async def _existing(client: httpx.AsyncClient, run_id: str) -> int | None:
    r = await client.get("Drafts", params={"$filter": f"Comments eq '{TAG} {run_id}'", "$select": "DocEntry"})
    if r.status_code >= 400:
        raise DraftError(f"SAP'даги лойиҳаларни текшириб бўлмади (HTTP {r.status_code})")
    found = (r.json() or {}).get("value") or []
    return int(found[0]["DocEntry"]) if found else None


async def create_in_sap(run_id: str, body: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None) -> int:
    """Posts the draft (or finds the one already there for this run) → its DocEntry."""
    async with httpx.AsyncClient(base_url=settings.sap_sl_url.rstrip("/") + "/", timeout=60.0, transport=transport,
                                 verify=settings.sap_sl_verify_tls) as client:
        await _session(client)
        found = await _existing(client, run_id)
        if found is not None:
            return found
        r = await client.post("Drafts", json=body)
        if r.status_code >= 400:
            raise DraftError(f"SAP лойиҳани қабул қилмади (HTTP {r.status_code})")
        return int((r.json() or {})["DocEntry"])


async def make(run_id: str, who: int, run_uuid: uuid.UUID) -> str:
    """The Director's «📝 SAP'да PO лойиҳаси»: fresh re-check, inside the approval, once."""
    from aipro import engine, flow, store
    from aipro.db import execute, fetch_one, log_action

    if not enabled():
        raise DraftError("SAP'га ёзиш уланмаган (эгасининг №5 қарори)")
    run = await store.get(run_id)
    approval = await fetch_one("SELECT * FROM aipro_approvals WHERE run_id = %s AND status = 'valid'", (run_id,))
    if run is None or approval is None:
        raise DraftError("Тасдиқ топилмади")
    done = await fetch_one("SELECT status, sap_doc_entry FROM aipro_po_drafts WHERE run_id = %s", (run_id,))
    if done is not None and done["status"] == "created":
        return f"SAP'да аллақачон бор: лойиҳа №{done['sap_doc_entry']}"
    if done is not None and done["status"] == "creating":
        raise DraftError("Лойиҳа ҳозир яратилмоқда — бир дақиқадан кейин текширинг")
    a, _snap, _pol = await flow.analyse_run(run, run_id=run_uuid, save=False)
    ok, problems = store.approval_covers(list(approval["lines"]), store.approval_lines(a))
    if not ok:
        raise DraftError("Маълумот ўзгарган — янги тасдиқ керак: " + "; ".join(problems[:5]))
    etas = [r.eta for r in a.results if r.decision in (engine.BUY, engine.ADJUST) and r.eta]
    body = payload(run_id, (run.get("supplier_codes") or [""])[0], list(approval["lines"]), min(etas) if etas else None)
    row = await fetch_one(
        """INSERT INTO aipro_po_drafts (run_id, status, payload, created_by) VALUES (%s, 'creating', %s::jsonb, %s)
           ON CONFLICT (run_id) DO UPDATE SET status = 'creating', error = NULL
           WHERE aipro_po_drafts.status = 'failed' RETURNING run_id""",
        (run_id, __import__("json").dumps(body, ensure_ascii=False), who))
    if row is None:
        raise DraftError("Лойиҳа ҳозир яратилмоқда ёки аллақачон бор")
    try:
        entry = await create_in_sap(run_id, body)
    except Exception as exc:  # noqa: BLE001 — recorded; a retry first looks for this run's draft in SAP
        await execute("UPDATE aipro_po_drafts SET status = 'failed', error = %s WHERE run_id = %s",
                      (type(exc).__name__, run_id))
        raise exc if isinstance(exc, DraftError) else DraftError("SAP билан алоқа узилди — қайта босинг") from exc
    await execute("UPDATE aipro_po_drafts SET status = 'created', sap_doc_entry = %s, created_at = now() "
                  "WHERE run_id = %s", (entry, run_id))
    await log_action(agent="aipro", action="aipro_draft_po", target_system="sap", status="success", run_id=run_uuid,
                     mode="write", payload={"lines": len(body["DocumentLines"])})
    return f"✅ SAP'да PO лойиҳаси яратилди: №{entry} (ҳақиқий буюртма эмас — SAP'да кўриб, ўзингиз тасдиқлайсиз)"
