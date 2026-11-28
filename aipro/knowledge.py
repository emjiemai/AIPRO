"""The versioned procurement knowledge base (spec: «Uploaded procurement skills, SOPs, supplier guides and Incoterms
references enter a versioned knowledge base after review … Record source, owner, effective date and expiry.
Uploaded text cannot override approval rules or access rights»).

The Director sends a document to AIPRO's bot with ``/bilim`` as its caption:
    /bilim Номи | тури | эгаси | амал қилиш санаси | тугаш санаси
(тури: sop, supplier_guide, incoterms, contract, policy, other; dates 01.12.2026, the last two may be empty).
The text is read (.txt / .md / .docx / .xlsx / .pdf, ≤ 5 MB, macros refused), stored as a draft and shown back;
✅ approves it (the same title's older version is retired), ❌ drops it. ``/bilim`` alone lists what is approved.

What it is used for: only ``search`` — the AI explanation (``ai.py``, not connected) may quote approved, current
documents. It never changes a figure, a decision, a policy value or who may see what. Retrieval is separate from any
model training (there is none).
"""

from __future__ import annotations

import hashlib
import io
import re
import uuid
import zipfile
from datetime import date
from typing import Any

KINDS = ("sop", "supplier_guide", "incoterms", "contract", "policy", "other")
MAX_TEXT = 200_000


class KnowledgeError(ValueError):
    """The text is what the Director is told."""


def parse_caption(caption: str) -> dict[str, Any]:
    """«/bilim Номи | тури | эгаси | 01.12.2026 | 31.12.2027» → fields. Pure."""
    from aipro.excel_in import parse_date

    body = re.sub(r"^/bilim(@\w+)?", "", caption.strip(), flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in body.split("|")]
    if len(parts) < 3 or not parts[0]:
        raise KnowledgeError("Изоҳ: /bilim Номи | тури | эгаси | амал қилиш санаси | тугаш санаси")
    kind = parts[1].lower()
    if kind not in KINDS:
        raise KnowledgeError("Тури: " + ", ".join(KINDS))
    effective = parse_date(parts[3]) if len(parts) > 3 and parts[3] else None
    expires = parse_date(parts[4]) if len(parts) > 4 and parts[4] else None
    if len(parts) > 3 and parts[3] and effective is None or len(parts) > 4 and parts[4] and expires is None:
        raise KnowledgeError("Сана тушунилмади — масалан 01.12.2026")
    if effective and expires and expires <= effective:
        raise KnowledgeError("Тугаш санаси амал қилиш санасидан кейин бўлсин")
    return {"title": parts[0][:200], "kind": kind, "owner": parts[2][:120], "effective_from": effective,
            "expires_on": expires}


def _docx_text(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        if any(n.endswith("vbaProject.bin") for n in z.namelist()):
            raise KnowledgeError("Макросли файл қабул қилинмайди")
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    xml = re.sub(r"</w:p>", "\n", xml)
    return re.sub(r"<[^>]+>", "", xml)


def extract(content: bytes, file_name: str) -> str:
    """Plain text from an uploaded document. Pure (pypdfium2 for PDF)."""
    name = file_name.lower()
    if len(content) > 5_000_000:
        raise KnowledgeError("Файл 5 МБ дан катта")
    if name.endswith((".txt", ".md", ".csv")):
        text = content.decode("utf-8", "ignore")
    elif name.endswith(".docx"):
        text = _docx_text(content)
    elif name.endswith(".xlsx"):
        from openpyxl import load_workbook

        from aipro.excel_in import OrderFileError, check_file

        try:
            check_file(content, name)
        except OrderFileError as exc:
            raise KnowledgeError(exc.text) from exc
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        text = "\n".join(" | ".join(str(c) for c in row if c not in (None, "")) for ws in wb.worksheets
                         for row in ws.iter_rows(values_only=True))
    elif name.endswith(".pdf"):
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(content)
        try:
            text = "\n".join(pdf[i].get_textpage().get_text_range() for i in range(len(pdf)))
        finally:
            pdf.close()
    else:
        raise KnowledgeError("Фақат .txt, .md, .docx, .xlsx ёки .pdf")
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        raise KnowledgeError("Файлда матн топилмади")
    return text[:MAX_TEXT]


def current(rows: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Approved documents in force today. Pure."""
    return [r for r in rows if r["status"] == "approved"
            and (r.get("effective_from") is None or r["effective_from"] <= today)
            and (r.get("expires_on") is None or r["expires_on"] > today)]


# ------------------------------------------------------------------------------------------------ database / bot

async def add(fields: dict[str, Any], text: str, file_name: str, who: int) -> dict[str, Any]:
    from aipro.db import fetch_one

    sha = hashlib.sha256(text.encode()).hexdigest()
    return await fetch_one(
        """INSERT INTO aipro_knowledge (title, kind, owner, effective_from, expires_on, version, text, file_name, sha,
                                        created_by)
           VALUES (%s, %s, %s, %s, %s, (SELECT coalesce(max(version), 0) + 1 FROM aipro_knowledge WHERE title = %s),
                   %s, %s, %s, %s) RETURNING id, version""",
        (fields["title"], fields["kind"], fields["owner"], fields["effective_from"], fields["expires_on"],
         fields["title"], text, file_name[:200], sha, who))


async def decide(kid: str, accept: bool, who: int) -> str:
    from aipro.db import fetch_one, transaction

    try:
        uuid.UUID(kid)
    except ValueError:
        return "missing"
    row = await fetch_one("SELECT id, title, status FROM aipro_knowledge WHERE id = %s", (kid,))
    if row is None or row["status"] != "draft":
        return "closed"
    async with transaction() as cur:
        if accept:
            await cur.execute("UPDATE aipro_knowledge SET status = 'retired' WHERE title = %s AND status = 'approved'",
                              (row["title"],))
        await cur.execute("UPDATE aipro_knowledge SET status = %s, reviewer = %s, reviewed_at = now() WHERE id = %s",
                          ("approved" if accept else "rejected", who, kid))
    return "approved" if accept else "rejected"


async def listing() -> list[dict[str, Any]]:
    from aipro.db import fetch_all
    from aipro.timeutil import today_local

    rows = await fetch_all("""SELECT id, title, kind, owner, version, effective_from, expires_on, status
                              FROM aipro_knowledge WHERE status = 'approved' ORDER BY title""")
    return current(rows, today_local())


async def search(query: str, limit: int = 3) -> list[dict[str, Any]]:
    """Approved documents in force, best full-text match first: title + a short passage around the words."""
    from aipro.db import fetch_all
    from aipro.timeutil import today_local

    if not query.strip():
        return []
    rows = await fetch_all(
        """SELECT title, kind, version, effective_from, expires_on, status,
                  ts_headline('simple', text, plainto_tsquery('simple', %s), 'MaxWords=60, MinWords=20') AS passage
           FROM aipro_knowledge
           WHERE status = 'approved' AND to_tsvector('simple', text) @@ plainto_tsquery('simple', %s)
           ORDER BY ts_rank(to_tsvector('simple', text), plainto_tsquery('simple', %s)) DESC LIMIT %s""",
        (query, query, query, limit * 3))
    return current(rows, today_local())[:limit]
