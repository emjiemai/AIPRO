"""AIPRO's settings — environment variables (Render: the aipro-api service; locally: .env)."""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# The Director's role slug in mgmg-agents (integrations/org_bot/roles.py). AIPRO reads people from mgmg-db.
DIRECTOR_ROLE = "operatsion_direktor"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development"
    log_level: str = "INFO"

    # AIPRO's own database (aipro-db): runs, snapshots, approvals, policy, the supplier-code map, deposits, its log.
    database_url: str = ""
    # mgmg-db, read-only, as aipro_reader (scripts/mgmg_reader.sql): SAP data and who is who. Nothing else.
    mgmg_reader_url: SecretStr = SecretStr("")

    # OMAI's database, read-only, as aipro_omai_reader (scripts/omai_reader.sql): its weekly ageing facts for AIPRO.
    # Empty = not connected: SAP's stock is used as it is.
    omai_reader_url: SecretStr = SecretStr("")

    # AIPRO's own Telegram bot (@BotFather) — never a company bot of mgmg-agents.
    aipro_telegram_bot_token: SecretStr = SecretStr("")
    # Telegram's webhook calls /telegram/webhook/<this>; also sent back as X-Telegram-Bot-Api-Secret-Token.
    aipro_webhook_secret: SecretStr = SecretStr("")
    # The service's public address; Render sets RENDER_EXTERNAL_URL itself.
    public_url: str = ""
    render_external_url: str = ""

    # The switch: off = the bot only says it is off; the loop does nothing.
    aipro_enabled: bool = False
    # Technical admins by Telegram ID, comma-separated (admin.py): state, switches, access — never company figures.
    aipro_admin_ids: str = ""
    # Who may upload besides the Director (comma-separated mgmg role slugs; «it» is never accepted).
    aipro_upload_roles: str = ""
    # Who besides the Director gets the cash figures in the workbook.
    aipro_cash_roles: str = "moliya"
    # 08:30 list of items running short, to the Director.
    aipro_digest_enabled: bool = False
    # Learning (learning.py): AIPRO's own daily sales copy, forecasts, Sunday backtests and proposals. Reads only
    # what mgmg-db already gives AIPRO; runs while AIPRO is switched off too, so history builds up.
    aipro_learning_enabled: bool = True
    # Monday 09:00 business results (measures.py) to the Director, unasked.
    aipro_measures_weekly: bool = True
    # Shared records for MIYA / CASH / PROFIT / STOCK (shared.py) — NOT CONNECTED: those agents don't exist yet.
    aipro_shared_records_enabled: bool = False

    # Draft POs in SAP (draft_po.py) — NOT CONNECTED: the owner's decision #5 (an SAP write path agreed with the
    # gateway owner). SAP Business One Service Layer; only drafts (Drafts / oPurchaseOrders), never a real PO.
    aipro_draft_po_enabled: bool = False
    sap_sl_url: str = ""  # e.g. https://<server>:50000/b1s/v1
    sap_sl_company: str = ""
    sap_sl_user: str = ""
    sap_sl_password: SecretStr = SecretStr("")
    sap_sl_verify_tls: bool = True
    sap_po_currency: str = "USD"

    # The AI (llm.py) — like HARI: OpenRouter, one model + fallbacks, a daily limit, providers that don't keep or
    # train on prompts. On as soon as OPENROUTER_API_KEY is set (the same key HARI uses works). It understands what
    # people write (agent.py) and explains; it never computes a figure. Without a key AIPRO reads keywords instead.
    aipro_ai_enabled: bool = True
    openrouter_api_key: SecretStr = SecretStr("")
    aipro_ai_model: str = "anthropic/claude-sonnet-5.5"
    aipro_ai_fallback_models: str = "google/gemini-3.8-flash,google/gemini-3.7-flash"
    aipro_ai_daily_limit: int = 500
    aipro_ai_timeout_seconds: float = 45.0
    aipro_ai_deny_data_collection: bool = True
    # Autopilot (autopilot.py): every working morning AIPRO finds what must be bought and sends the Director ready
    # proposals per supplier, at most this many a day. Runs only while AIPRO_ENABLED is on.
    aipro_autopilot: bool = True
    aipro_autopilot_max_suppliers: int = 5

    # 1C «Бухгалтерия для Узбекистана» on Clobus, OData, read-only — the cash position.
    onec_odata_url: str = ""
    onec_login: str = ""
    onec_password: SecretStr = SecretStr("")

    @property
    def onec_configured(self) -> bool:
        return bool(self.onec_odata_url.strip() and self.onec_login.strip() and self.onec_password.get_secret_value())

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in (p.strip() for p in self.aipro_admin_ids.split(",")) if x.isdigit()}

    @property
    def webhook_token(self) -> str:
        """What goes into the webhook's path and Telegram's secret header: hex made from AIPRO_WEBHOOK_SECRET. Render
        generates that as base64 («+ / =»), which Telegram refuses (only A-Z a-z 0-9 _ -) and «/» breaks the path."""
        import hashlib

        secret = self.aipro_webhook_secret.get_secret_value()
        return hashlib.sha256(f"aipro-webhook:{secret}".encode()).hexdigest() if secret else ""

    @property
    def base_url(self) -> str:
        return (self.public_url or self.render_external_url).strip().rstrip("/")


settings = Settings()
