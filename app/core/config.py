"""Application settings.

Every value the app reads comes from here. Nothing touches ``os.environ`` directly,
so there is exactly one place to look when a deployment misbehaves.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── app ────────────────────────────────────────────────────────────
    environment: Literal["local", "production"] = "local"
    debug: bool = False
    app_name: str = "Hamdaz ERP"
    api_prefix: str = "/api/v1"

    # ── database ───────────────────────────────────────────────────────
    #: Azure Postgres requires TLS, so keep ``?sslmode=require`` on the URL.
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
    #: Throw a pooled connection away once it is this old, rather than waiting
    #: to find out it is dead.
    #:
    #: ``pool_pre_ping`` alone is not enough. It checks a connection when the
    #: pool hands it out, which catches one that died while idle — but not one
    #: the gateway drops in the seconds between that check and the query, and
    #: that is exactly what a long-lived pool against Azure produces: a 500
    #: reading "server closed the connection unexpectedly" on a request that
    #: did nothing wrong. Azure's gateway cuts idle connections at around five
    #: minutes, so this stays comfortably under it.
    db_pool_recycle_seconds: int = 240
    #: Test each pooled connection before handing it out. Safe, but one extra
    #: round trip per session — about a quarter of a second from a machine far
    #: from the database, several times per assistant turn. Off trades that for
    #: the rare request that meets a connection the network cut while idle
    #: (``db_pool_recycle_seconds`` retires most of those first).
    db_pool_pre_ping: bool = True

    # ── Entra ID (Microsoft) ───────────────────────────────────────────
    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: str = ""
    #: A certificate for SharePoint's own API (list attachments), which answers
    #: an app-only token got with the client secret "Unsupported app only
    #: token" — it takes certificate sign-in only. Base64 of one PEM holding the
    #: private key and the certificate; the certificate (no key) is uploaded to
    #: the app registration under Certificates & secrets. Blank: the secret is
    #: used, and attachments can't be read.
    azure_sharepoint_cert_b64: str = ""
    #: Must byte-for-byte match a Redirect URI on the app registration.
    azure_redirect_uri: str = "http://localhost:8000/api/v1/auth/callback"

    # ── SharePoint (proposals) ─────────────────────────────────────────
    #: The Proposals list is READ ONLY from here. SharePoint is where the team
    #: actually works; this app shows their rows and never writes back.
    sharepoint_site_id: str = (
        "hamdaz1.sharepoint.com,cb8b4419-4f8e-41c9-ad24-377727cf5e79,"
        "9ded8786-1497-489f-a53c-9d316bc9b7e7"
    )
    sharepoint_proposals_list_id: str = "58ac33c7-f42e-4b27-afb0-4af09d90b397"
    #: The timezone the Proposals **site** is set to, which is not the UAE.
    #: It is SharePoint's default, US Pacific, so a "BCD UAE Time" typed as
    #: 8:29 AM is stored as 8:29 AM Pacific — 15:29 UTC — and read as UTC it
    #: comes out eleven hours late (found 2026-09-28: bids closing at 9, 10,
    #: 12 and 1 read as 8 PM to 12:30 AM). The list's times are the clock
    #: people typed on this zone, and they meant ``sharepoint_meant_timezone``.
    #: Change this only if the site's regional settings are changed — and
    #: then the times already stored would need re-typing, so better not to.
    sharepoint_site_timezone: str = "America/Los_Angeles"
    #: The timezone the people typing the list's times mean.
    sharepoint_meant_timezone: str = "Asia/Dubai"
    #: The list as a person opens it. Every link to a task is this plus the
    #: item id, which is the only construction SharePoint actually documents:
    #:
    #:   {list_url}/DispForm.aspx?ID={id}   the task
    #:   {list_url}/Attachments/{id}        its attachments
    #:
    #: Configured rather than taken from Graph. Graph's ``webUrl`` for a list
    #: item is ``.../Proposals/412_.000`` — an internal handle that does not
    #: render — so deriving a link from it means reshaping a value that was
    #: never a link. This is one string, it changes only if the site is moved,
    #: and it makes the URLs the same whether or not Graph returned anything.
    sharepoint_proposals_list_url: str = (
        "https://hamdaz1.sharepoint.com/sites/ProposalTeam/Lists/Proposals"
    )

    # ── the document library supplier quotes are filed in ──────────────
    #: The Documents library of the **Test** site, which is the one place in
    #: SharePoint this app is allowed to write. Everything else there is read
    #: only — the Proposals list above most of all, and nothing here goes near
    #: it. Configured as a literal for the same reason the site and list ids
    #: above are: it changes only if the library is moved, and reading it from
    #: somewhere else at startup would make the destination harder to see, not
    #: easier.
    #:
    #: Set to blank to switch filing off entirely; uploads then stay in the
    #: database, which is the system of record either way.
    #: The Documents library of the ProposalTeam site, where the proposal team
    #: keeps a folder per task under "Proposal Team Channel". Chosen by the
    #: user on 2026-09-25 to replace the Test site's attachments2 folder: the
    #: paperwork for a bid belongs with the bid.
    quote_drive_id: str = (
        "b!GUSLy45PyUGtJDd3J89eeYaH7Z2XFJ9IpTydMWvJt-eWH0ljFA62TbLTydbo8eBd"
    )
    #: The folder within that library that holds one folder per task. A
    #: quote's documents go into ``<task folder>/Quote request <ref>/``.
    quote_drive_folder: str = "Proposal Team Channel"
    #: Where a quote raised with no task behind it files its documents —
    #: a folder beside the task folders, so nothing is invented as a task.
    quote_drive_unlinked_folder: str = "_Quotes without a task"
    #: Make each new Proposals task its folder under the root above, named
    #: after its title — what the Power Automate flow did until it was turned
    #: off on 2026-10-23 (its last folder: 10:53 that day). Runs with the
    #: mirror loop, so only where MIRROR_SYNC_ENABLED is on. A folder that is
    #: already there, by title or by event number, is used rather than doubled.
    task_folders_enabled: bool = True
    #: Tasks created on or after this day (UTC) get a folder; older ones are
    #: left alone. The day the flow stopped, so the tasks it missed are filled.
    task_folders_since: date = date(2026, 10, 23)
    #: Copy the files attached to those tasks in the list into their folders —
    #: straight into the task folder, never over a file of the same name, and
    #: ones attached later as they are attached.
    task_files_enabled: bool = True

    @property
    def files_to_drive(self) -> bool:
        """Whether uploaded documents are filed to the library at all. Blank
        switches filing off; the rows are then recorded unfiled and say so."""
        return bool(self.quote_drive_id.strip())

    # ── costing defaults ───────────────────────────────────────────────
    # What the house puts on a quote the moment a supplier is chosen, where
    # the documents left a gap. All of it lands as editable rows and cells,
    # labelled as defaults; a zero switches that default off. See
    # ``app/quoting/costing.py``.
    #: VAT on every line that has none. UAE standard rate.
    costing_default_tax_name: str = "VAT"
    costing_default_tax_percent: Decimal = Decimal("5")
    #: Import duty on the CIF value, set on a bid that imports and has none.
    costing_default_duty_percent: Decimal = Decimal("5")
    #: Cargo insurance, as a rated row over the goods, on an import.
    costing_default_insurance_percent: Decimal = Decimal("1")
    #: The bank's or the card's cut, as a rated row over the goods, put on
    #: every priced quote SWITCHED OFF — counted by default it priced quotes
    #: over the Zoho estimate (QT-001862: 52.59 against 51.06 a unit). The
    #: rate it starts at when somebody switches it on, on the Landed cost
    #: tab. 0 leaves the row off the sheet altogether.
    costing_default_bank_charge_percent: Decimal = Decimal("3")

    # ── Zoho Books (quotes) ────────────────────────────────────────────
    #: READ ONLY, like SharePoint. Zoho Books is where quotes are actually
    #: written; this app only reads them. The scope on the refresh token should
    #: be ZohoBooks.estimates.READ so that stays true even by accident.
    #:
    #: Deliberately absent from validate_runtime(): Entra must be configured or
    #: nobody can sign in at all, but an unconfigured Zoho should fail at
    #: /api/v1/quotes with a clear message rather than stop the app booting.
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    #: Permanent — Zoho refresh tokens do not expire, and refreshing does not
    #: issue a new one. This value is reused for the life of the integration.
    zoho_refresh_token: str = ""
    zoho_organization_id: str = ""
    #: Only the *accounts* host needs configuring. The API host is whatever the
    #: refresh response hands back as ``api_domain``, so the data centre does
    #: not have to be guessed twice.
    zoho_accounts_url: str = "https://accounts.zoho.com"
    #: Payroll invoices: really create them in Zoho Books. **Off.** While off,
    #: "Create in Zoho" checks the invoice against Zoho with reads only and
    #: writes nothing — the user asked for exactly that while Zoho is the live
    #: production books ("as of now we dont need the real zoho"). An env
    #: setting, not a screen toggle, so it cannot be flipped by a click; the
    #: user sets PAYROLL_ZOHO_INVOICE_WRITE themselves when they choose.
    payroll_zoho_invoice_write: bool = False

    @property
    def zoho_app_base(self) -> str:
        """Where a quote lives in the Zoho Books UI, for deep links.

        Derived from the accounts host so it follows the data centre without a
        second setting: ``accounts.zoho.eu`` implies ``books.zoho.eu``. The API
        host cannot be used here — ``www.zohoapis.com`` serves the API, not the
        app, and a link to it goes nowhere a person can read.
        """
        host = self.zoho_accounts_url.rstrip("/").replace("accounts.zoho", "books.zoho")
        return f"{host}/app/{self.zoho_organization_id}"

    @property
    def zoho_configured(self) -> bool:
        return bool(
            self.zoho_client_id
            and self.zoho_client_secret
            and self.zoho_refresh_token
            and self.zoho_organization_id
        )

    # ── Claude (quote extraction) ──────────────────────────────────────
    #: Create this at console.anthropic.com — it cannot be generated from here.
    anthropic_api_key: str = ""
    #: Required for an *identity-linked* key, which must name the workspace it
    #: acts in; without it every request is a 400. An ordinary organisation key
    #: does not need it, so this stays optional and is only sent when set.
    #: Console -> Settings -> Workspaces, an id beginning ``wrkspc_``.
    anthropic_workspace_id: str = ""
    #: Opus 5 by design. Extraction mistakes on a supplier quote are expensive
    #: in a way the model price difference is not: at roughly twenty
    #: comparisons a month this costs a few dollars, and one misread unit price
    #: costs more than a year of the saving.
    anthropic_model: str = "claude-opus-5"
    #: Extraction only. Left empty it follows ``anthropic_model``.
    #:
    #: Worth setting separately because the two calls are different jobs. Reading
    #: a quote is transcription, and it is output-heavy — a page of line items is
    #: far more tokens out than in, and output is what the bill is made of.
    #: Deciding whether two part numbers are the same item is judgement, is
    #: output-light, and is where a wrong answer costs money. So the cheap model
    #: belongs on extraction, if anywhere, and never on matching.
    #:
    #: claude-sonnet-5 cuts extraction roughly in half; claude-haiku-4-5 by about
    #: three quarters. Both are more likely to slip on a scan or an odd layout,
    #: which is a real trade and therefore yours to make, not a default.
    anthropic_extract_model: str = ""
    #: Reading a document is not a reasoning task. Medium keeps extraction
    #: cheap; the comparison step that has to judge equivalence uses high.
    anthropic_extract_effort: str = "medium"

    @property
    def extract_model(self) -> str:
        """The model that reads documents. Falls back to the main one."""
        return self.anthropic_extract_model or self.anthropic_model

    @property
    def claude_configured(self) -> bool:
        return bool(self.anthropic_api_key)

    # ── a text model for the documents, optional ───────────────────────
    #: The deterministic readers do the work. A model is the second pass for
    #: what they cannot settle, tried in this order with fallback: Anthropic
    #: first while its credit lasts (the user's call, for testing), then the
    #: free tiers, which ration by the day. A refusal of any kind — a rate
    #: limit, an empty credit balance — moves to the next name, so one
    #: running dry never fails an upload. Names: anthropic, groq, cerebras,
    #: openrouter, ollama. A provider with no key is skipped, so a blank .env
    #: means no model.
    llm_providers: str = "anthropic,groq,cerebras,openrouter"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    cerebras_api_key: str = ""
    cerebras_model: str = "gpt-oss-120b"
    openrouter_api_key: str = ""
    openrouter_model: str = "nvidia/nemotron-3.5-lightning:free"
    #: A machine of ours running Ollama, e.g. http://192.168.1.20:11434/v1.
    ollama_base_url: str = ""
    ollama_model: str = "nemotron-3.5-lightning"
    llm_timeout_seconds: float = 60.0
    #: Roughly 6,000 tokens: under the free tiers' per-minute allowance with
    #: room for the answer. Longer documents keep their head and tail.
    llm_max_input_chars: int = 24_000

    @property
    def text_model_configured(self) -> bool:
        from app.core.llm import providers_from

        return bool(providers_from(self))

    # ── AI agents ──────────────────────────────────────────────────────
    #: The model behind every agent step that needs one (reading documents,
    #: thinking, summaries, drafts). Haiku 5.5 because the user asked for low
    #: cost (2026-10-15): $0.10 in / $0.50 out per million tokens, so a run is
    #: a fraction of a cent. Everything that can be done without a model is.
    agent_model: str = "claude-haiku-5-5"
    #: low, medium, high. Low keeps answers short and the bill small.
    agent_effort: str = "low"
    #: Whether a step may search the web when its own switch asks to. Off
    #: switches it off for every agent: each search carries a fee on top.
    agent_web_search: bool = True
    #: Searches one step may make.
    agent_web_max_uses: int = 5
    #: The companion's "what is this?" asks the free models first (Groq and the
    #: rest of LLM_PROVIDERS, Claude left out). When every free one is busy it
    #: falls back to AGENT_MODEL — fractions of a cent — unless this is off,
    #: in which case it says it is busy instead. The user wanted it free
    #: (2026-10-15).
    agent_explain_paid_fallback: bool = True
    #: Mail an agent's owner when a run needs their answer and when it ends —
    #: sent as them, to them, through Graph. Only ever the owner. Off: the
    #: user wants agents to talk in Teams, not by mail (2026-10-15).
    agent_email_notify: bool = False
    #: The always-on half: start an agent whose trigger is "A task is assigned
    #: to me" as soon as the Proposals mirror shows a new task in its owner's
    #: name, and pick up runs a restart cut off. Off in development, like the
    #: other loops — and it needs MIRROR_SYNC_ENABLED for a fresh mirror.
    agent_triggers_enabled: bool = False
    #: The team whose members are given Nova, the presales agent.
    nova_team_slug: str = "presales"
    #: For testing: every email an agent sends goes to this address instead
    #: of the supplier, its subject naming who it was for. Empty: as addressed.
    agent_mail_redirect: str = ""
    #: The one switch that lets agent emails reach the suppliers they are
    #: addressed to — and only on the live server, with no redirect set. Off
    #: (the default), an agent's email goes to AGENT_MAIL_REDIRECT or nowhere.
    #: The user's rule (2026-10-16): only to the test inbox until they say so.
    agent_mail_live: bool = False
    #: Watch owners' inboxes for replies to the RFQs their agents sent, every
    #: few minutes, and tell them in Teams. Off in development like the other
    #: loops; the run page's "Check for replies" works either way.
    agent_watch_replies: bool = False
    #: A Teams Workflows webhook ("When a Teams webhook request is received" →
    #: "Post card in a chat or channel"). Each card carries the owner's email
    #: as ``recipient`` so one flow can post to each person's chat. Empty: no
    #: Teams cards.
    agent_teams_webhook_url: str = ""
    #: A second Power Automate flow, for questions: "When an HTTP request is
    #: received" → "Post adaptive card and wait for a response" (to
    #: ``recipient``) → HTTP POST the answer to ``callback_url``. When set, an
    #: agent waiting on its owner asks in Teams as well as in the app, and the
    #: run carries on from whichever is answered first. The callback must be
    #: reachable from the internet, so it works from the deployed API (set
    #: PUBLIC_BASE_URL), not from a laptop.
    agent_teams_ask_url: str = ""

    # ── Nova in Teams: the chat ────────────────────────────────────────
    #: Answer chats with Nova, the Teams bot. Off until the bot is registered
    #: and the trial is wanted. See app/nova.
    nova_chat_enabled: bool = False
    #: The bot's own app registration (Azure Bot, single tenant): its id and
    #: secret. Incoming messages must be signed for this id; replies are sent
    #: with a token got with the secret.
    nova_app_id: str = ""
    nova_app_secret: str = ""
    #: Who may chat with it, by email, comma-separated; "*" lets in everyone
    #: with an account here. The trial is Sebin only (the user's rule: live
    #: tests with Sebin only).
    nova_allowed_emails: str = "sebin@hamdaz.com"
    #: Recent messages Nova keeps in view; older ones are folded into a
    #: summary.
    nova_history_messages: int = 12
    #: A reply that takes longer than this is given without the model, from
    #: what was found in the data.
    nova_reply_seconds: float = 8.0

    # ── IT Support in Teams: the agent as a person's account ───────────
    #: Answer Teams chats sent to the IT Support account, as that account,
    #: through Graph: the messages are read and the replies sent with its own
    #: delegated sign-in (``python -m app.itsupport.connect``). Off until the
    #: trial is wanted; the trial runs from a laptop. See app/itsupport.
    it_support_chat_enabled: bool = False
    #: The account the agent speaks as; the sign-in must be this account.
    it_support_email: str = "itsupport@hamdaz.com"
    #: Whose chats it answers, by email, comma-separated. Anyone else's chat
    #: with the account is left alone, for a person to answer. The trial:
    #: Sebin only.
    it_support_allowed_emails: str = "sebin@hamdaz.com"
    #: How often the chat is checked for a new message, in seconds. Graph has
    #: no push for a laptop, so this is most of the wait before a reply.
    it_support_poll_seconds: float = 1.5
    #: Where the account's sign-in is kept on this machine, encrypted with a
    #: key from SESSION_SECRET. Gitignored.
    it_support_token_file: str = ".itsupport-token"
    #: The chat's model providers, fastest first, from those configured for
    #: LLM_PROVIDERS; blank keeps LLM_PROVIDERS' order.
    it_support_chat_providers: str = ""
    #: Messages of the chat the model is shown, the newest last.
    it_support_history_messages: int = 30
    #: What to call people whose Teams name says otherwise, as
    #: "email=Name,email=Name". Blank: the first word of their Teams name.
    it_support_names: str = ""
    #: Long-term memory: a few notes per person, updated by the model once a
    #: conversation has been quiet this long, given to every reply. Kept in
    #: a local file on this machine (gitignored). See app/itsupport/memory.py.
    it_support_memory_enabled: bool = True
    it_support_memory_idle_minutes: float = 10
    it_support_memory_file: str = ".itsupport-memory.json"
    #: How often each person's tasks are read from the Proposals list, for
    #: the chat to know them and for the due check-ins, in minutes.
    it_support_work_refresh_minutes: float = 5
    #: Before a reply, the person's tasks are read from the list again when the
    #: last read is older than this, in seconds, so an answer about their work
    #: is about it now (the user, 2026-11-18: "realtime data").
    it_support_live_seconds: float = 60
    #: The feature switches saved on the settings page (``app.itsupport.features``),
    #: written over the worker's copy; empty means every feature at its default.
    it_support_features: dict[str, bool] = {}
    #: A trial on this machine (the user, 2026-11-18: "test with me, no other
    #: managers or super users"): only these people are answered and messaged by
    #: this process, whatever the settings page says, and every message sent
    #: unasked goes to the first of them. It doesn't take the lease, so
    #: production keeps answering everyone else (take these people off the
    #: page's list meanwhile, or both answer them). A status is filed only on a
    #: task with "test" in its title, and a message to a colleague comes to the
    #: trial chat instead. Blank: no trial.
    it_support_trial_only: str = ""
    #: In a trial, the features on for this process only ("all", or keys with
    #: commas), so the page's switches, which production shares, stay as they are.
    it_support_trial_features: str = ""
    #: In a trial, the morning brief's time (HH:MM, IST) for this process only.
    it_support_trial_brief_at: str = ""
    #: During the trial: end each reply with how long it took and who wrote it.
    it_support_show_timing: bool = False
    #: Due-today check-ins: IT Support messages a person first when a task of
    #: theirs on the Proposals list has its BCD today ("saw you've got ...
    #: due at 5 PM, need a hand?"). Off until the user says to send; preview
    #: with ``python -m app.itsupport.due``. See app/itsupport/due.py.
    it_support_due_enabled: bool = False
    #: How often the Proposals list is read for today's BCDs, in minutes.
    it_support_due_check_minutes: float = 10
    #: When a check-in may go, in IT_SUPPORT_DUE_ZONE: office hours, and the
    #: working days (Monday = 0; the team works Monday to Saturday).
    it_support_due_zone: str = "Asia/Kolkata"
    it_support_due_from: str = "09:00"
    it_support_due_until: str = "17:00"
    it_support_due_days: str = "0,1,2,3,4,5"
    #: Everyone's check-ins sent into this one person's chat instead, marked
    #: as a test, for a trial. Blank: each goes to the task's holder.
    it_support_due_test_to: str = ""
    #: New features are tried on this one person until it's set blank (the
    #: user, 2026-11-19: "don't test with real users, only ask Sebin"): the
    #: "submitted without a costing" ask goes only into their chat, marked
    #: whose it is, and a task's files are fetched only for them. Blank: live.
    it_support_try_to: str = "sebin@hamdaz.com"
    #: Which tasks were already asked about, on this machine. Gitignored.
    it_support_due_asked_file: str = ".itsupport-asked.json"
    #: The morning brief: one message to each person at the start of their
    #: working day (in IT_SUPPORT_DUE_ZONE, on IT_SUPPORT_DUE_DAYS) with what
    #: closes today. Off until the user says to send. See app/itsupport/brief.py.
    it_support_brief_enabled: bool = False
    it_support_brief_at: str = "09:30"
    #: The brain: a model with tools working the ERP as the person chatting
    #: (app/itsupport/brain.py). Off: the older chat (talk.py) answers.
    it_support_brain_enabled: bool = True
    #: The providers it tries, in order; blank: LLM_PROVIDERS' order. Rules
    #: answer first in any case (worker). Haiku leads (the user, 2026-11-13:
    #: "very intelligent even on the low model; we can use Haiku"); the free
    #: ones stand in when Claude can't be reached. Groq's free tier (8,000
    #: tokens a minute) can't carry a turn with a few lookups on its own.
    it_support_brain_providers: str = "anthropic,groq,cerebras"
    #: gpt-oss reasoning on the free providers: low | medium | high.
    it_support_free_reasoning: str = "medium"
    #: Claude's model for the brain: Haiku, cheap enough to lead.
    it_support_brain_model: str = "claude-haiku-5-5"
    #: low | medium | high | xhigh | max, for Claude. High: understanding
    #: what they mean matters more than a second saved.
    it_support_brain_effort: str = "high"
    #: The web app's address for links in replies; blank: FRONTEND_URL.
    it_support_link_url: str = ""
    #: What the agent may do per ERP module, over the defaults in
    #: app/itsupport/erp.py MODES: "module=off|read|write,...", e.g.
    #: "hr=off,leave=write". Finance and payroll are always off. Each person
    #: still only reaches the modules the access screen gives them.
    it_support_module_modes: str = ""
    #: After a message, wait this long for more before answering, so a few
    #: messages in a row are answered as one, in seconds.
    it_support_gather_seconds: float = 2.5
    #: A file sent with no words: wait this long for them to type what it's
    #: for before asking, in seconds.
    it_support_file_wait_seconds: float = 8.0
    #: Sound turned into words with Groq's Whisper (GROQ_API_KEY).
    it_support_voice_enabled: bool = True
    it_support_voice_model: str = "whisper-large-v3"
    #: The language it is heard in ("" lets Whisper guess; it guessed Bengali
    #: for Indian English on 2026-11-19).
    it_support_voice_language: str = "en"
    #: Words turned into sound (Azure Speech): the key and region of a Speech
    #: or AI Services resource, and the voice.
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    it_support_voice_replies: bool = True
    it_support_voice_reply_voice: str = "en-US-AvaMultilingualNeural"
    #: The voice of the phone app's assistant when it is talked with.
    phone_voice: str = "en-US-Ava:DragonHDLatestNeural"

    # ── quote verification ─────────────────────────────────────────────
    #: The second check before a quote goes for approval: our code
    #: recalculates the cost sheet, and this model reads the supplier's own
    #: documents beside it (app/quoting/verification.py). Haiku 5.5 is the
    #: user's choice (2026-11-30), for cost: well under a cent a check.
    quote_check_model: str = "claude-haiku-5-5"
    #: Off leaves the check to our own recalculation alone.
    quote_check_ai: bool = True
    #: Haiku reads PDFs page by page; a slow answer must not hold up a send.
    quote_check_timeout_seconds: float = 90.0
    #: The mailbox quote approval mail and verification reports are sent from
    #: (the user's choice, 2026-11-30: IT Support, not the requester's own).
    #: The person who sent it is copied and is who a reply goes to. Blank
    #: sends from IT_SUPPORT_EMAIL.
    quote_mail_from: str = ""
    #: The model that reads who a supplier is off their quotation, on the
    #: Summary tab's "Read details with AI" (app/quoting/details_reader.py).
    #: Haiku 5.5, the user's choice (2026-11-30) after it matched Opus on three
    #: real quotations at a thirtieth of the cost (about 0.1–0.2 US cents a
    #: read). Set "claude-opus-5-5" for a harder document.
    supplier_details_model: str = "claude-haiku-5-5"

    # ── attendance on WhatsApp ─────────────────────────────────────────
    #: Azure Communication Services, for check-in links on WhatsApp
    #: (app/attendance/whatsapp.py). Set in the App Service settings: the
    #: resource's connection string and the WhatsApp channel's registration id.
    #: Either blank, and nothing goes on WhatsApp.
    whatsapp_acs_connection_string: str = ""
    whatsapp_channel_id: str = ""
    whatsapp_language: str = "en"
    #: The approved templates (WhatsApp Manager names), one per message.
    whatsapp_template_checkin: str = "attendance_checkin"
    whatsapp_template_reminder: str = "attendance_reminder"
    whatsapp_template_checkout: str = "attendance_checkout"
    #: A trial: every WhatsApp check-in message goes to this one number
    #: instead, saying whose it was. Blank: to each person.
    whatsapp_test_to: str = ""

    # ── enquiry analysis ───────────────────────────────────────────────
    #: The Claude model that reads a tender's documents and looks new items up
    #: on the web, through ANTHROPIC_API_KEY (the user's choice, 2026-10-06,
    #: after the OpenAI credit ran out). See app/enquiries/claude.py.
    enquiry_model: str = "claude-opus-5-5"
    #: How hard it thinks: low, medium, high. Medium is the model's default.
    enquiry_effort: str = "medium"

    #: Look new items up on the web during every analysis. The user asked for
    #: it automatic (2026-10-05); it is the part of a run that costs the most.
    enquiry_web_search: bool = True
    #: At most this many new items are looked up per run, in batches.
    enquiry_web_max_lines: int = 30
    #: "Recently" means within this many months; older is "in our history".
    enquiry_recent_months: int = 12
    #: The task folder's subfolder the analysis reports are filed into.
    enquiry_report_folder: str = "Enquiry analysis"

    # ── the background loops ───────────────────────────────────────────
    #: How often the local copy of the Proposals list is refreshed. Every read
    #: that matters — matching an email, counting somebody's workload — goes to
    #: the mirror, so this is the only thing that touches SharePoint on a timer
    #: and its cost is one list read.
    mirror_sync_seconds: int = 120
    #: How often to ask SharePoint for the list's newest modification time —
    #: one tiny request — and sync the moment it moves. This is what makes a
    #: task assigned in SharePoint reach the ranking in seconds rather than at
    #: the next full sync. The full sync above still runs on its own timer,
    #: because a deleted row moves nothing.
    mirror_watch_seconds: int = 10
    #: Off in development and in tests. A background loop that fires against a
    #: live SharePoint list from somebody's laptop is not what anybody meant.
    mirror_sync_enabled: bool = False

    # ── the Ariba tender reader ────────────────────────────────────────
    #: The supplier login on SAP Business Network. Read only: the reader opens
    #: the Events list and nothing else. See app/ariba.
    ariba_username: str = ""
    ariba_password: str = ""
    #: Off in development and in tests, like the mirror: a laptop must not
    #: sign in to a customer's portal on a timer.
    ariba_enabled: bool = False
    #: How often to look at the mirror for new tenders. A database query, not
    #: a visit to Ariba — the portal is only opened when there is something new.
    ariba_check_seconds: int = 120
    #: Tenders arrive in bursts. Wait this long after the newest one so three
    #: or four that land together cost one visit, not four.
    ariba_settle_seconds: int = 180
    #: Never visit more often than this, whatever arrives.
    ariba_min_gap_seconds: int = 1800
    #: And never more than this many times in a day.
    ariba_max_visits_per_day: int = 12
    #: Sign-ins a day, apart from visits — most visits reuse the saved session
    #: and sign in not at all. Once they are used and the session ends, the
    #: reader waits for the next day.
    ariba_max_logins_per_day: int = 5
    #: The End Time column is shown in the browser's time zone, so the reader's
    #: browser is put in the one the dates should mean.
    ariba_timezone: str = "Asia/Dubai"
    #: What a tender number looks like, in the Proposals title and the Ariba
    #: title alike — ADNOC's ten-digit 6000… numbers.
    ariba_reference_pattern: str = r"\b6\d{9}\b"
    #: Correct the "BCD UAE Time" column of the matching Proposals row when it
    #: disagrees with Ariba's End Time. Off: the differences are only recorded,
    #: as a preview of what would be written.
    ariba_fix_bcd: bool = False
    #: How often BCD is compared with the events already held, besides after
    #: every visit. A SharePoint read, not an Ariba visit.
    ariba_bcd_check_seconds: int = 1800

    @property
    def ariba_configured(self) -> bool:
        return bool(self.ariba_username and self.ariba_password)

    # ── publishing the priority score ──────────────────────────────────
    #: The one place this app writes a ranking outside its own database: the
    #: ``useranalytics`` list, one row per person, rewritten whenever the live
    #: standing changes. Off by default for the same reason the loop above is —
    #: a laptop running the tests must not rewrite a list other tools read.
    analytics_publish_enabled: bool = False
    #: A different site from the Proposals list. The ranking is not the team's
    #: working list and does not belong beside it.
    analytics_site_id: str = (
        "hamdaz1.sharepoint.com,52e0ecb1-8055-49e9-b53e-0a09e104e909,"
        "ba62d842-3d14-4a06-bdf5-ab56c9023b33"
    )
    analytics_list_id: str = "f5795790-d64c-4eb5-a5ff-e8312a94e618"
    analytics_list_url: str = "https://hamdaz1.sharepoint.com/sites/Test/Lists/useranalytics"

    # ── careers (the public application links) ─────────────────────────
    #: The origin this API is reached at from outside, used to build the share
    #: links HR copies. Left empty the links are built from the request itself,
    #: which is right in development and wrong the moment a proxy rewrites the
    #: host — so set it in production.
    public_base_url: str = ""
    #: A separate careers site, if one exists. Set it and the share link points
    #: there instead of at the page this API serves; that site fetches the same
    #: token through the JSON endpoint. Either way the candidate never reaches
    #: an ERP URL.
    careers_url: str = ""
    #: Applications accepted per opening from one address per hour. Best effort
    #: and in-process — it is a brake on a bored person with a form, not a
    #: defence against a distributed flood, and it resets on deploy.
    application_rate_limit: int = 10

    def share_base(self, request_base: str = "") -> str:
        """Where a candidate-facing link points."""
        for candidate in (self.careers_url, self.public_base_url, request_base):
            if candidate:
                return candidate.rstrip("/")
        return ""

    def form_api_base(self, request_base: str = "") -> str:
        """Where the JSON form lives. Never the careers site — that is a client."""
        return (self.public_base_url or request_base or "").rstrip("/")

    # ── the website's contact form ─────────────────────────────────────
    #: Messages accepted from one address per hour. The same brake as the
    #: careers forms — in-process, best effort, reset on deploy — and tighter,
    #: because nobody genuinely sends a company six enquiries in an hour.
    website_enquiry_rate_limit: int = 5
    #: Who is mailed each new enquiry, comma-separated.
    website_enquiry_recipients: str = "hello@hamdaz.com"
    #: The Entra mailbox the notice is sent as. Graph sends as a real account,
    #: so there is no sensible default: empty means no email — the enquiry is
    #: still stored and still raised in the app, and the log says why no mail.
    website_enquiry_sender: str = ""
    #: A Teams channel webhook for a copy of each new enquiry. Empty: in the app
    #: and by email only.
    website_enquiry_teams_webhook_url: str = ""

    @property
    def website_enquiry_recipient_list(self) -> list[str]:
        return [e.strip() for e in self.website_enquiry_recipients.split(",") if e.strip()]

    # ── HR calendar email ──────────────────────────────────────────────
    #: Mail holidays and notices that HR has set to "Send by email", once per
    #: person, from their "show from" day (see app/hr/calendar_mail.py). Off by
    #: default so a laptop sharing the database never mails staff; set it on
    #: the production backend.
    hr_calendar_mail_enabled: bool = False
    #: The mailbox it is sent from. Blank: IT_SUPPORT_EMAIL.
    hr_calendar_mail_from: str = ""
    #: For a trial: when set (comma-separated), only these addresses are
    #: mailed. Everyone else is left unmailed and unrecorded, so they still get
    #: it once the trial list is cleared.
    hr_calendar_mail_only_to: str = ""
    #: Not before this office time (Dubai) on a day: nobody gets a holiday mail
    #: at 2 a.m. because an entry was saved late.
    hr_calendar_mail_from_time: str = "09:00"

    @property
    def hr_calendar_mail_only_list(self) -> set[str]:
        return {e.strip().lower() for e in self.hr_calendar_mail_only_to.split(",") if e.strip()}

    # ── notifications on phones (app/push) ─────────────────────────────
    #: The loop that sends them. Unset: production only, as a laptop on the
    #: same database would send too.
    push_worker_enabled: bool | None = None
    #: For a trial: when set (comma-separated), only these people's phones get
    #: anything, whatever is sent.
    push_only_to: str = ""

    @property
    def push_worker_on(self) -> bool:
        if self.push_worker_enabled is not None:
            return self.push_worker_enabled
        return self.environment == "production"

    @property
    def push_only_list(self) -> set[str]:
        return {e.strip().lower() for e in self.push_only_to.split(",") if e.strip()}

    # ── machine callers ────────────────────────────────────────────────
    #: Lets a service call this API with a header instead of a user session.
    #: Unset means header auth is off entirely — an empty key must never
    #: authenticate anyone, which is why this is checked rather than compared.
    hamdaz_api_key: str = ""

    # ── session ────────────────────────────────────────────────────────
    #: Signs the session cookie. Rotating it logs everyone out, which is the
    #: correct response to a suspected leak.
    session_secret: str = "change-me"
    session_ttl_minutes: int = 60 * 8
    session_cookie_name: str = "hamdaz_session"
    #: How long a phone stays remembered for attendance without being used:
    #: each check-in page visit renews it (app/attendance/passes.py). Only the
    #: check-in page and the person's own day; the rest of the ERP still needs
    #: the session above.
    attendance_remember_days: int = 30
    #: The transient cookie holding OAuth state + PKCE verifier between the
    #: redirect to Microsoft and the callback. Minutes, not hours, by design.
    login_state_cookie_name: str = "hamdaz_login"
    login_state_ttl_minutes: int = 10

    cookie_secure: bool = False
    #: "lax" is correct when the API and frontend share a registrable domain
    #: (localhost:3000 -> localhost:8000 counts). Two different
    #: *.azurewebsites.net hosts do NOT: azurewebsites.net is on the Public
    #: Suffix List, so those are cross-site and need "none" plus cookie_secure.
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    cookie_domain: str | None = None

    @field_validator("cookie_domain", mode="before")
    @classmethod
    def _blank_domain_is_none(cls, value: object) -> object:
        """An empty value means "no domain", not a domain that is empty.

        Leaving a setting blank is how a portal says "unset", and there is no
        way to say it otherwise. Passed through, ``""`` reaches the browser as
        ``Domain=`` on the session cookie, which a browser is entitled to throw
        the whole cookie away over — and a dropped session cookie looks like
        sign-in quietly not working rather than like a configuration mistake.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    #: Mail people about quotes — sent for approval, decided, commented on,
    #: reopened. On by default: an approval nobody is told about waits until
    #: somebody happens to look. Turn it off in a sandbox rather than mailing
    #: colleagues while somebody clicks around.
    notify_by_email: bool = True

    # ── frontend ───────────────────────────────────────────────────────
    #: Where the browser lands after a successful sign-in, and the address the
    #: link in an approval email points at.
    frontend_url: str = "http://localhost:3000"
    #: Where the mail watch creates the task for a new tender. The **Proposals
    #: Test** list on the Test site — a copy of the Proposals list's columns —
    #: while it is tested; the code refuses the real Proposals list for now.
    #: Blank: tasks are kept only in the app's own test table.
    mailwatch_task_site_url: str = "https://hamdaz1.sharepoint.com/sites/Test"
    mailwatch_task_site_id: str = (
        "hamdaz1.sharepoint.com,52e0ecb1-8055-49e9-b53e-0a09e104e909,"
        "ba62d842-3d14-4a06-bdf5-ab56c9023b33"
    )
    mailwatch_task_list_id: str = "fb27f225-106f-4c8a-9925-d5b939511e05"
    #: Run the mail watch's background loop on this server: read the CEO's
    #: mail, create new tenders' tasks, post the Teams cards. Unset, it runs in
    #: production only — a laptop shares the live database and the Teams
    #: connection, so its loop would read, create tasks and post cards taking
    #: turns with production's. Its buttons on the page still work anywhere.
    mailwatch_worker_enabled: bool | None = None

    @property
    def mailwatch_worker_on(self) -> bool:
        if self.mailwatch_worker_enabled is not None:
            return self.mailwatch_worker_enabled
        return self.environment == "production"

    #: The logo in the footer of the Teams cards. Teams fetches it itself, so it
    #: must be a public address — the live frontend's, not localhost.
    teams_card_logo_url: str = (
        "https://calm-sky-08cea4100.6.azurestaticapps.net/hamdaz-logo.png"
    )
    #: The party popper either side of a won order's congratulations: the
    #: animated Fluent 🎉 that Teams itself uses, transparent (an animated
    #: PNG, so a client that won't play it shows it still), from a public
    #: CDN, pinned to one commit so it never changes.
    teams_card_popper_url: str = (
        "https://cdn.jsdelivr.net/gh/Tarikul-Islam-Anik/Animated-Fluent-Emojis"
        "@55e1dceff489121c3f7c7a7ec4f4d401d2cbd53e/Emojis/Activities/Party%20Popper.png"
    )
    #: The won-order banner's own images, once the frontend that has them is
    #: deployed: its teams/ folder, e.g.
    #: https://calm-sky-08cea4100.6.azurestaticapps.net/teams — banner.jpg
    #: (the violet background) and popper-left.png / popper-right.png
    #: (bursting outwards). Empty: the popper above on both sides, on a plain
    #: banner. An address that isn't deployed yet gives broken images.
    teams_card_images_url: str = ""
    #: Where the links in the overdue-task follow-up mails point. Its own
    #: setting, and production by default, because those mails reach real
    #: people from whichever backend sent them — a laptop included — and a
    #: localhost link in somebody's inbox opens nothing. ``frontend_url``
    #: stays local so signing in on a laptop still lands on the laptop.
    followup_link_url: str = "https://calm-sky-08cea4100.6.azurestaticapps.net"
    #: NoDecode stops pydantic-settings JSON-decoding this before the validator
    #: below runs, which is what lets a plain comma-separated env var work.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )

    #: The phone app in Safari, for iPhones: where its web version is served.
    #: That address may call the API with a phone sign-in (never with the web's
    #: cookie, app/core/public.py) and take a Microsoft sign-in (app/auth/phone.py).
    #: Comma-separated; blank switches it off.
    phone_web_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["https://hamdaz-attendance--iphone.expo.app"]
    )

    @field_validator("cors_origins", "phone_web_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        # Env vars arrive as a string; a JSON array also has to keep working.
        if isinstance(v, str) and not v.strip().startswith("["):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @property
    def authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.azure_tenant_id}"

    @property
    def issuer(self) -> str:
        return f"{self.authority}/v2.0"

    @property
    def jwks_uri(self) -> str:
        return f"{self.authority}/discovery/v2.0/keys"

    def validate_runtime(self) -> None:
        """Fail fast on configuration that only breaks once a user tries to log in."""
        missing = [
            name
            for name in ("azure_tenant_id", "azure_client_id", "azure_client_secret")
            if not getattr(self, name)
        ]
        if missing:
            raise RuntimeError(f"Entra ID not configured: {', '.join(missing)} unset")

        if self.environment == "production":
            if self.session_secret == "change-me":
                raise RuntimeError("SESSION_SECRET must be set in production")
            if not self.cookie_secure:
                raise RuntimeError("COOKIE_SECURE must be true in production")
        if self.cookie_samesite == "none" and not self.cookie_secure:
            # Browsers silently drop SameSite=None without Secure.
            raise RuntimeError("cookie_samesite='none' requires cookie_secure=true")


@lru_cache
def get_settings() -> Settings:
    return Settings()
