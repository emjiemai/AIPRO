"""Central configuration, loaded once from .env.

Every credential in the project comes through this module — nothing is hardcoded
(security rule #3). Import ``settings`` and read attributes off it.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """All runtime configuration for the Command Center.

    Values come from the process environment, falling back to ``.env`` at the
    project root. Secrets are wrapped in ``SecretStr`` so they never leak into
    logs or tracebacks; call ``.get_secret_value()`` at the point of use.

    Raises:
        pydantic.ValidationError: if a required variable is missing entirely.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- General ---
    tz: str = "Asia/Tashkent"
    environment: str = "production"
    log_level: str = "INFO"
    dry_run: bool = False

    # --- PostgreSQL ---
    # Render (and most managed-Postgres hosts) inject one connection string
    # instead of discrete fields. When DATABASE_URL is set it wins outright;
    # the postgres_* fields below are only used for local/VPS setups.
    database_url: str = ""
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "mgmg"
    postgres_user: str = ""
    postgres_password: SecretStr = SecretStr("")

    # --- SAP Business One Service Layer ---
    # Currency to assume for a SAP AR invoice when the gateway's get_invoices
    # response carries no recognizable currency field of its own.
    #
    # USD, not UZS: MGMG's SAP AR invoices are issued in dollars (confirmed by
    # the business owner directly, and corroborated by the data itself --
    # balances come through as 9764.31 / 6329.11 / 1841.43, i.e. fractional
    # amounts in the thousands. Uzbek sum invoices are neither fractional nor
    # that small; read as UZS those same figures would mean a hotel owes
    # roughly 75 cents). The gateway does not reliably send a currency field,
    # so defaulting this to UZS silently relabeled every real dollar invoice
    # as so'm across the daily brief, the receivables alert and OPS Manager
    # Bot alike. An explicit currency from SAP always wins over this -- see
    # push_handler._extract_currency.
    sap_default_currency: str = "USD"

    # --- SAP gateway push (the gateway's own machine pushes here; see
    # scripts/sap-gateway-push/ and integrations/sap/push_handler.py) ---
    sap_push_webhook_secret: SecretStr = SecretStr("")

    # --- Public address of mgmg-api, for links printed on QR codes ---
    # Set PUBLIC_BASE_URL to the address clients should see (ideally a domain
    # of the company's own, so printed codes survive a change of hosting).
    # Render sets RENDER_EXTERNAL_URL on web services; it's the fallback.
    public_base_url: str = ""
    render_external_url: str = ""

    # --- Client feedback page at /f (QR codes) ---
    feedback_enabled: bool = True
    # --- Google review pages at /r, /r/garmin (integrations/api/review_page.py) ---
    # Each branch's own "Get more reviews" link from its Google Business
    # Profile: "yunusobod=https://g.page/r/…/review;vuzgorodok=…;abay=…;minor=…".
    # A branch without a link shows "тез орада" and gets no QR card.
    google_review_urls: str = ""

    # --- Read-only database viewer at /db (integrations/api/db_viewer.py) ---
    # Empty = the page doesn't exist (404). Set a long random password in
    # Render's mgmg-shared group to switch it on; log in with any name.
    db_viewer_password: SecretStr = SecretStr("")

    # --- Encrypted backups for the office computer (integrations/backup/dump.py, 2026-10-10) ---
    # BACKUP_SECRET: a long random string; the office script's links carry it.
    # BACKUP_PUBLIC_KEY: the owner's GnuPG PUBLIC key (the armored text,
    # "-----BEGIN PGP PUBLIC KEY BLOCK-----"…). The private key never comes
    # here — it stays in the owner's password vault. Either empty = /backup
    # doesn't exist (404).
    backup_secret: SecretStr = SecretStr("")
    backup_public_key: str = ""

    # --- Verifix (face-ID attendance, A4; integrations/verifix/) ---
    # Read-only. Client id + secret come from Verifix: Администрирование ->
    # Настройки -> Внешние системы -> Клиенты OAuth2 для сервера для компании
    # (client credentials, a role with read access to the attendance report
    # and time kinds). Empty = attendance stays out of the brief and the bot.
    # The address is fixed in integrations/verifix/client.py on purpose: old
    # VERIFIX_BASE_URL values from the removed 2026-09 integration may still
    # sit in env groups and must not redirect the credentials anywhere else.
    verifix_enabled: bool = True
    verifix_client_id: str = ""
    verifix_client_secret: SecretStr = SecretStr("")
    # The other way in (Verifix docs: "Basic auth", deprecated but working):
    # a Verifix user's login as "user@company" and password. Then
    # VERIFIX_FILIAL_ID — the organisation's ID — is required. Used only when
    # the client id/secret above are empty.
    verifix_login: str = ""
    verifix_password: SecretStr = SecretStr("")
    # The organisation's ID: required with VERIFIX_LOGIN/PASSWORD; with client
    # credentials only if Verifix says so (the client already names the organisation).
    verifix_filial_id: str = ""
    # Arriving up to this many minutes after the schedule's start is on time.
    verifix_late_grace_minutes: int = 5

    # --- 1C on Clobus (OData, read-only; integrations/onec/) ---
    # The database's OData address (https://clobus.uz/a/acc313/61458/odata/standard.odata/)
    # and the OData service user made in 1C: Администрирование → Синхронизация
    # данных → Настройки стандартного интерфейса OData → Авторизация.
    # The duties register (2026-11-02, integrations/org_bot/duties.py): a Google Sheet shared with the service
    # account (Editor); empty = the Boss's example of 02.11 (duties.SEED) is the register.
    duties_sheet_id: str = ""
    # KPI (2026-11-03, the owner: «KPI from only the data we have»): "simple" = daily reports 50 % + given tasks 50 %
    # (on time 1, late ½, not done 0); "full" = the Director's six parts of 30.09 (goals, tasks, ratings, volume,
    # process, commitment).
    kpi_mode: str = "simple"
    onec_odata_url: str = ""
    onec_login: str = ""
    onec_password: SecretStr = SecretStr("")

    # --- BILLZ 2.0 (shop tills; integrations/billz/) ---
    # The integration key from BILLZ: Настройки → Компания → Ключи интеграции.
    # Read-only use: shop sales in the brief and the Director's answers.
    billz_enabled: bool = True
    billz_secret_token: SecretStr = SecretStr("")

    # --- Billz → SAP check (agents/billz-sap-check, 2026-10-03) ---
    # Every shop cheque must reach SAP as an A/R invoice the same day. The SAP
    # warehouses the shops sell from: "G.A._01,05,G.A._02" for every shop, or
    # per shop "GARMIN ABAY=G.A._01,05;GARMIN MALIKA=21" (names as in BILLZ).
    # G.A._02 ("Garmin Tanita"): the shop's Tanita scales (2026-10-03 test run).
    billz_sap_check_enabled: bool = True
    # Trial (2026-10-03): until the owner confirms the first results match the
    # shop, the check goes to the admin in Admin Bot, not the Director.
    # BILLZ_SAP_CHECK_TRIAL=false sends it to the Director (+ the roles below).
    billz_sap_check_trial: bool = True
    billz_sap_warehouses: str = "G.A._01,05,G.A._02"
    # Who else gets it besides the Director: role slugs, comma-separated
    # (e.g. "garmin_manager,buxgalteriya"). The Garmin manager runs the shops
    # (2026-10-14); his morning brief also shows the result while on trial.
    billz_sap_check_roles: str = "garmin_manager"
    # 2026-11-03 (the owner: «we don't need these 3 briefs in the morning»): the Director no longer gets the Billz → SAP
    # check, the Lead Agent's summary or the receivables alert at 08:00 — the checks still run and are kept (/kiritish,
    # /farqlar, /lidlar, his questions). True brings one back.
    billz_sap_check_to_director: bool = False
    lead_agent_summary_enabled: bool = False
    receivables_alert_enabled: bool = False

    # --- Garmin competitors (2026-10-19, agents/garmin-competitors) ---
    # Who else sells Garmin in Uzbekistan (OLX, Google) and for how much, to the Garmin manager once a
    # week in the 08:00 job, on this weekday (0 = Monday … 6 = Sunday; Thursday), and /raqobat any time.
    garmin_competitors_enabled: bool = True
    # Explanations (2026-10-22, the Boss): each morning, absent yesterday / report not sent → asked why.
    explanations_enabled: bool = True
    # Report bonus (2026-10-22, the owner): each morning, a report of yesterday sent by the person themselves
    # → +REPORT_BONUS_POINTS KPI, told politely; a missed one is told no point was given. Roles: comma-separated.
    report_bonus_roles: str = "garmin_sotuv"
    report_bonus_points: int = 1
    garmin_competitors_weekday: int = 3

    # --- Garmin AI bot leads (POST /webhooks/garmin-lead/{secret}) ---
    # The same long random value goes into the Garmin bot's COMMAND_CENTER_SECRET.
    garmin_leads_secret: SecretStr = SecretStr("")

    # --- Telegram ---
    # Every scheduled agent (CEO Daily Brief, Receivables, Lead Agent) sends
    # through integrations/org_bot/notify.py via OPS_MANAGER_BOT_TELEGRAM_BOT_TOKEN
    # (below) to whoever currently holds the Director role, so the Director
    # only ever talks to two bots: OPS Manager Bot and Admin Bot.

    # --- Admin Bot (employee access approval) ---
    admin_bot_telegram_bot_token: SecretStr = SecretStr("")
    admin_bot_telegram_chat_id: str = ""  # the admin's own chat -- join-request cards land here
    admin_bot_webhook_secret: SecretStr = SecretStr("")
    # Optional hardening: if set, only this Telegram user id's Accept/Reject
    # taps are honored -- granting system access has a big blast radius, so
    # this checks the clicker, not just the button. 0 = disabled (whoever can
    # see the button is trusted).
    admin_bot_admin_user_id: int = 0

    # --- OPS Manager Bot (AI task routing) ---
    # No ops_manager_bot_telegram_chat_id -- it replies to whoever messaged
    # it, resolved per-sender via the employees table, not a fixed destination.
    ops_manager_bot_telegram_bot_token: SecretStr = SecretStr("")
    ops_manager_bot_webhook_secret: SecretStr = SecretStr("")
    # Its own model chain on OpenRouter, independent of OPENROUTER_MODEL (which
    # the Lead Agent uses), so the two can be moved separately.
    # Switched from DeepSeek to OpenRouter + Gemini 3.8 Flash on 2026-09-14,
    # verified live against this bot's real prompts first: correct routing
    # (including "kechagi reportlarni yozib ber" -> crm_agent, which DeepSeek
    # got wrong), Russian in -> Russian out, and "$" amounts kept as dollars.
    # Fallback is Gemini 3.7 Flash: same price and provider, so a 3.8 outage
    # degrades to a known-good model instead of failing the reply.
    ops_manager_bot_model: str = "google/gemini-3.8-flash"
    ops_manager_bot_fallback_models: str = "google/gemini-3.7-flash"
    # The Director's analyst (2026-10-07, org_bot/analyst.py): a question is
    # answered by the AI looking things up itself in SAP, 1C, BILLZ, Verifix
    # and the bot's own data — read-only tools only. Off = the old one-source
    # answer. Rounds = how many times it may look something up per question.
    ops_analyst_enabled: bool = True
    ops_analyst_max_rounds: int = 6
    # Schema first, then rows (2026-11-09): the analyst gets the analyst.* views' structure and writes one read-only
    # SELECT (query_db) instead of reading whole SAP kinds. Off = the old tools only. Rows / time per query are capped.
    analyst_sql_enabled: bool = True
    analyst_sql_timeout: str = "4s"
    analyst_sql_max_rows: int = 200
    # A Director's message that looks like a question starts the analyst while the router still decides (2026-11-09:
    # the router took ~8 s before every answer); its answer is dropped if the router says it is a task.
    ops_router_speculative: bool = True
    # The last look at an analyst answer (2026-11-11, answer_polish.py): a small fast model fixes spelling only; code
    # keeps the original if any figure, name, tag or line changed. Empty model or off = answers go as written.
    # The 08:00 / 16:00 / 17:00 jobs from mgmg-api's own loop (2026-11-11, api/scheduler.py) instead of Render cron
    # services. Off = only the Render crons (if they still exist) start them.
    internal_jobs_enabled: bool = True
    answer_check_enabled: bool = True
    answer_check_model: str = "google/gemini-3.8-flash"
    # Cheque photos (2026-10-14, org_bot/cheques.py): a photo the Director sends
    # is read by the AI; a cheque with every detail goes to these roles
    # (comma-separated role slugs) with the photo, otherwise the bot asks him.
    # Off = every photo goes to the people list as before.
    # The CEO brief's top (2026-10-16, the owner): the company's vision and
    # mission exactly as he wrote them — hidden while empty, never made up.
    company_vision: str = ""
    company_mission: str = ""
    cheque_reader_enabled: bool = True
    cheque_recipient_roles: str = "buxgalteriya"
    # AIPRO — the procurement agent (2026-11-24, integrations/procurement/, spec 38). Off until switched on: /xarid
    # (upload an Excel order → BUY / ADJUST / WAIT / DO NOT ORDER / HOLD workbook, the Director approves) and the
    # 30-minute watch. Who may upload besides the Director (comma-separated role slugs; never «it» — IT sees no
    # figures); who gets the cash figures; the 08:30 shortage digest to the Director (off by default).
    aipro_enabled: bool = False
    aipro_upload_roles: str = ""
    aipro_cash_roles: str = "moliya"
    aipro_digest_enabled: bool = False

    # --- Lead Agent on/off ---
    # Off unless explicitly turned on: every run spends SerpAPI, Tavily and
    # OpenRouter credits. Paused 2026-09-16, resumed 2026-09-30 — production
    # has LEAD_AGENT_ENABLED=true in Render's mgmg-shared group (the dashboard
    # owns it); false pauses it from the next 08:00 run.
    lead_agent_enabled: bool = False

    # --- Daily reports on/off ---
    # Off unless explicitly turned on (paused 2026-09-18, not in use yet).
    # When off, the 16:00/17:00 jobs send nothing and open no rows, and the
    # morning brief hides its "didn't report" section — otherwise it would
    # keep naming the last test day's non-reporters indefinitely. Set
    # DAILY_REPORTS_ENABLED=true in Render's mgmg-shared group to start.
    daily_reports_enabled: bool = False

    # --- Task tracker (A3 in the owner's AI agent plan) ---
    # Deadline reminders to employees, one overdue notice to the Director, and
    # the Friday scorecard. On by default: it only ever acts on a deadline the
    # Director set, so nothing is sent until a task has one. Set
    # TASK_TRACKER_ENABLED=false in Render's mgmg-shared group to pause it.
    task_tracker_enabled: bool = True
    # Accepting manager (2026-11-12): on a task card the Director may let a TEAM_OF manager (today the Garmin
    # manager) check the proof instead of himself — offered only when every ticked person is in that manager's
    # team and he isn't one of them. TASK_ACCEPTER_ENABLED=false hides the choice (tasks already given keep theirs).
    task_accepter_enabled: bool = True
    # Proof hint (2026-11-12): when a task has an expected result, the proof TEXT (never the file) and that result go
    # to the AI for one advisory line on the review card («🤖 Маслаҳат (қарорни сиз қиласиз): …»); it never decides.
    # Off until the owner decides on personal data before AI (IT instruction rule 4).
    task_proof_hint_enabled: bool = False
    # ⛔ helper (2026-11-12): under a ⛔ the assigner gets «🙋 Ёрдамчи тайинлаш» — a normal task draft for someone
    # else (the blocked person left out), the blocker shown only to him on the draft. Off until the owner agrees: it is
    # a new relay exception (spec 08). Accepting the help task asks the blocked person ▶️ / ⛔, never unblocks itself.
    task_helper_enabled: bool = False
    # Escalation ladder (2026-11-12, the 08:00 task-tracker morning): an overdue task still not reached its department
    # manager (TEAM_OF) after TASK_ESCALATE_MANAGER_DAYS goes to him — or his deputy (/xodimlar 👥) when he isn't at
    # work today; after TASK_ESCALATE_DIRECTOR_DAYS to the Director when he didn't assign it himself. A blocked task:
    # the manager after TASK_BLOCKED_MANAGER_DAYS, every Director after TASK_BLOCKED_DIRECTOR_DAYS («still blocked»).
    # Each step once per task; employees are never messaged by it. TASK_ESCALATION_ENABLED=false stops the ladder
    # (today's day-0 overdue lists stay).
    task_escalation_enabled: bool = True
    task_escalate_manager_days: int = 1
    task_escalate_director_days: int = 3
    task_blocked_manager_days: int = 2
    task_blocked_director_days: int = 4

    # --- Data quality (B4) ---
    # Monday 08:00 report to the admin chat (IT), never to the Director:
    # invoices with no sales person, stale or capped SAP feeds, employees
    # without names, undated tasks, unreadable payment dates.
    data_quality_enabled: bool = True

    # --- 30-day cash calendar (B2) ---
    # Monday 08:00 to the Director and accountants: open invoices by due date
    # coming in, approved written payments going out.
    cash_calendar_enabled: bool = True


    # --- Monthly KPI (E1) ---
    # 08:00 on the 1st to the Director and HR: last month per person.
    monthly_kpi_enabled: bool = True
    # A daily report not in by 22:00 (2026-10-15, the Director): this many KPI points off
    # that month's total, and the person is told. 0 = no minus, the report still closes at 22:00.
    report_miss_penalty: int = 1

    # Days a customer has to pay when SAP's invoice has no payment terms (its due date is the
    # invoice date — 19.10.2026: every invoice showed as overdue the day after). AR_PAYMENT_DAYS.
    ar_payment_days: int = 30

    # --- Written permission requests (EMJ-SOP-ADM-01) ---
    # The SOP allows an electronic approval only in the system the director
    # officially designates, with the approver and the decision history kept
    # (§3) -- which is why every request here stores who decided, when, and an
    # append-only event trail. Have the director sign the one-page addendum
    # naming this bot before relying on it.
    permissions_enabled: bool = True
    # Deputies who may also decide, besides whoever holds the Director role:
    # comma-separated Telegram user ids. The SOP lets a deputy decide only
    # with written authority (§3), so this list is deliberately explicit
    # rather than derived from a role. Empty = the Director alone decides.
    permission_deputy_telegram_ids: str = ""
    # B1 payment gate (owner's AI agent plan): who decides by amount, as
    # "limit_in_som:telegram_id" pairs, e.g. "5000000:111,20000000:222" =
    # up to 5 mln so'm -> 111, up to 20 mln -> 222, above that -> the Director.
    # The limits are the business's to write, so empty (the default) keeps
    # every request going to the Director and deputies as before. Only whole
    # so'm amounts are routed; "0", other currencies and unreadable amounts
    # always go to the Director.
    permission_approval_tiers: str = ""

    # --- Lead Agent sources ---
    serpapi_api_key: SecretStr = SecretStr("")
    # Google Programmable Search (2026-10-20): the competitor agent's search when both are set
    # (the engine searches the Uzbek shop sites set in it); SerpAPI otherwise and for the Lead Agent.
    google_search_api_key: SecretStr = SecretStr("")
    google_search_cx: str = ""
    tavily_api_key: SecretStr = SecretStr("")
    # eTender UZEX / xt-xarid / data.egov.uz endpoints: added once confirmed
    # against the real n8n workflow (their sites serve an SPA shell, not JSON,
    # at any plausible guessed API path — see integrations/tenders/README.md).

    # --- AI provider (Lead Agent qualification) ---
    # Both OpenRouter and DeepSeek's own API are OpenAI-compatible chat
    # completion endpoints, so one client handles either — this setting picks
    # which one, so switching back later is a one-line env change, not a
    # code change.

    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_model: str = "google/gemini-3.8-flash"
    # Comma-separated models tried in order when the primary fails. Free
    # (":free") models share a congested pool and returned 429 on 3 of 4 local
    # test runs, so a chain ending on cheap paid capacity is what makes this
    # agent survive unattended every morning.
    openrouter_fallback_models: str = "google/gemini-3.7-flash"


    # --- Google Sheets (Lead Agent storage) ---
    google_service_account_json: SecretStr = SecretStr("")  # full JSON key, not a file path
    google_leads_sheet_id: str = ""

    # --- Agent write gate (security rule #1) ---
    agent_writes_enabled: bool = False

    # --- Bot kill switch ---
    # One flag, checked at every entry point that can send or receive on
    # Admin Bot / OPS Manager Bot's tokens: both webhook routes (incoming
    # Telegram updates) and notify_directors() (the scheduled agents' outgoing
    # sends -- CEO Daily Brief, Receivables, Lead Agent all route through
    # OPS Manager Bot's token, so this also silences those). Flip back to
    # false and restart to resume -- nothing is deleted or reconfigured.
    bots_frozen: bool = False
    # Message budget (F5, 2026-11-13, integrations/org_bot/budget.py): a person's OPS Manager messages a day; past
    # it, buttonless messages from these agents wait for tomorrow's one morning message. false = only count.
    message_budget_per_day: int = 12
    # Holiday / birthday greetings (2026-11-18, T-0052, org_bot/greetings.py): from the duties sheet's two tabs.
    greetings_enabled: bool = True
    # The Boss's morning package after the brief picture (2026-11-19, org_bot/morning_digest.py): the report calendar,
    # yesterday's sales in detail, the reports in full, what everyone did.
    morning_digest_enabled: bool = True
    # AI documenter (2026-11-17, integrations/reports/documenter.py): Graphviz for diagrams (the Docker image has
    # it); GRAPHVIZ_LIB_DIR only for a Graphviz unpacked outside the system paths (a laptop's tests).
    graphviz_dot: str = "dot"
    graphviz_lib_dir: str = ""
    # AI checker (2026-11-16, integrations/org_bot/ai_checker.py): decides what waited for the Boss's tap.
    ai_checker_enabled: bool = True
    ai_checker_kinds: str = "explanation,late_report,task_proof,reschedule"
    # 2026-11-18 (the owner): a task proof's file (photo, PDF, Word, Excel) is read for the checker (proof_files.py).
    ai_checker_read_files: bool = True
    message_budget_enforce: bool = True
    message_budget_defer_agents: str = "duty-tasks,task-tracker"

    # --- Business rules ---
    default_currency: str = "UZS"
    usd_uzs_reference_rate: int = 12800

    # --- Derived ---
    @property
    def postgres_dsn(self) -> str:
        """libpq connection string for psycopg.

        Prefers ``DATABASE_URL`` (Render's convention: ``postgres://user:pass@host/db``,
        possibly with ``?sslmode=require``) when set, since psycopg accepts a
        URL directly. Falls back to discrete fields for local/VPS setups.
        """
        if self.database_url:
            return self.database_url
        return (
            f"host={self.postgres_host} port={self.postgres_port} "
            f"dbname={self.postgres_db} user={self.postgres_user} "
            f"password={self.postgres_password.get_secret_value()}"
        )

    @property
    def permission_deputy_ids(self) -> list[int]:
        """Deputy approvers' Telegram ids, parsed from the comma-separated setting.

        Returns:
            Numeric ids; anything unparseable is skipped rather than raising,
            so one typo in the dashboard can't take the whole flow down.
        """
        ids: list[int] = []
        for part in self.permission_deputy_telegram_ids.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.append(int(part))
        return ids

    @property
    def public_url(self) -> str:
        """The address printed on QR codes ("" when neither setting is known)."""
        return (self.public_base_url or self.render_external_url).strip().rstrip("/")

    @property
    def onec_configured(self) -> bool:
        """1C's OData address, login and password are all set."""
        return bool(
            self.onec_odata_url.strip().startswith("https://")
            and self.onec_login.strip()
            and self.onec_password.get_secret_value()
        )

    @property
    def billz_configured(self) -> bool:
        """BILLZ is switched on and has its integration key."""
        return bool(self.billz_enabled and self.billz_secret_token.get_secret_value().strip())

    @property
    def verifix_auth(self) -> str | None:
        """'oauth' (client id + secret), 'basic' (login + password + filial id), or None."""
        if not self.verifix_enabled:
            return None
        if self.verifix_client_id.strip() and self.verifix_client_secret.get_secret_value():
            return "oauth"
        if self.verifix_login.strip() and self.verifix_password.get_secret_value() and self.verifix_filial_id.strip():
            return "basic"
        return None

    @property
    def verifix_configured(self) -> bool:
        """Verifix is switched on and has a complete way to log in."""
        return self.verifix_auth is not None

    def missing_placeholders(self) -> list[str]:
        """Return names of settings still holding a ``[PLACEHOLDER]`` value.

        Used by every entry point to refuse to run against live systems before
        the operator has filled in real credentials.

        Returns:
            Field names whose value still looks like an unfilled placeholder.
        """
        unfilled: list[str] = []
        for name in self.model_fields:
            raw = getattr(self, name)
            value = raw.get_secret_value() if isinstance(raw, SecretStr) else raw
            if isinstance(value, str) and value.startswith("[") and value.endswith("]"):
                unfilled.append(name)
        return unfilled


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings once per process.

    Returns:
        The cached ``Settings`` instance.

    Raises:
        pydantic.ValidationError: on malformed values (e.g. non-integer port).
    """
    return Settings()


settings = get_settings()
