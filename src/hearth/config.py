"""Settings, read from the environment and from .env in the Hearth home folder.

Secrets are kept out of reprs so they can never end up in a trace or a log line.

Model providers (HEARTH_LLM_PROVIDER):
  groq          Groq, free tier, no card. Key: GROQ_API_KEY (default)
  gemini        Google Gemini API, free tier. Key: GEMINI_API_KEY
  ollama        A local model through Ollama. No key, nothing leaves the machine
  openai_compat Any OpenAI-compatible endpoint: HEARTH_LLM_BASE_URL + HEARTH_LLM_API_KEY
  anthropic     Anthropic Claude. Key: ANTHROPIC_API_KEY
HEARTH_LLM_MODE=replay plays back recorded responses instead and needs no key at all.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

LLM_MODES = frozenset({"live", "replay"})
HEARTH_MODES = frozenset({"sandbox", "real", "trial"})
# Trial mode: real-mode code against a local test mail server and the fictional household.
# These credentials only open that local server; they are test values, not secrets.
TRIAL_ADDRESS = "elodie@fenwick-household.test"
TRIAL_PASSWORD = "trial-password-local-only"
# The bundled recordings in tests/cassettes were made on this date. Replay runs use it as
# "today" unless HEARTH_TODAY says otherwise, so due dates and reminders line up.
REPLAY_DATE = date(2026, 11, 28)
# The receiving server whose Authentication-Results header Hearth trusts, by IMAP host.
KNOWN_AUTH_SERVERS = {"imap.gmail.com": "mx.google.com", "imap.googlemail.com": "mx.google.com"}
TRIAL_AUTH_SERVER = "hearth-trial-mail"
PLANNER_MODES = frozenset({"batch", "loop"})
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    base_url: str | None
    key_env: str | None
    planner: str
    extractor: str
    min_interval_s: float
    model_hint: str
    planner_mode: str = "loop"


PRESETS: dict[str, ProviderPreset] = {
    "gemini": ProviderPreset(
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY",
        "gemini-2.5-flash",
        "gemini-2.5-flash",
        4.0,
        "flash",
        "loop",
    ),
    "groq": ProviderPreset(
        "groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        2.0,
        "gpt-oss",
        "batch",
    ),
    "ollama": ProviderPreset(
        "ollama",
        "http://127.0.0.1:11434/v1",
        None,
        "qwen2.5:7b-instruct",
        "qwen2.5:7b-instruct",
        0.0,
        "qwen",
        "batch",
    ),
    "openai_compat": ProviderPreset(
        "openai_compat",
        None,
        "HEARTH_LLM_API_KEY",
        "",
        "",
        0.0,
        "",
    ),
    "anthropic": ProviderPreset(
        "anthropic",
        None,
        "ANTHROPIC_API_KEY",
        "claude-opus-5-5",
        "claude-opus-5-5",
        0.0,
        "claude",
    ),
}


@dataclass(frozen=True)
class Settings:
    home: Path
    llm_mode: str
    llm_provider: str
    llm_base_url: str | None
    model_planner: str
    model_extractor: str
    models_pinned: bool
    planner_mode: str
    planner_effort: str
    extractor_effort: str
    llm_min_interval_s: float
    dashboard_port: int
    sandbox_port: int
    faults: frozenset[str]
    today: date | None = None
    llm_api_key: str | None = field(default=None, repr=False)
    approval_secret: str | None = field(default=None, repr=False)
    # sandbox: act only on the local sandbox (fictional household). real: your household,
    # your mailbox (read-only), emails to you, and supplier emails you approve.
    hearth_mode: str = "sandbox"
    household_dir: Path | None = None
    imap_host: str = "imap.gmail.com"
    imap_user: str | None = None
    imap_folder: str = "INBOX"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    imap_port: int = 993
    smtp_user: str | None = None
    household_email: str | None = None
    # Backup model when the configured one is down. Empty: the other role's model.
    model_fallback: str | None = None
    mail_poll_minutes: int = 10
    # Your receiving mail server's name in the Authentication-Results header it adds
    # (Gmail: mx.google.com). Empty: known from the IMAP host where possible.
    mail_authserv_id: str | None = None
    # Who the dashboard's clicks are credited to. A person: "human:dashboard". A script
    # driving the dashboard (to record a video, say) says so: "script:<name>", so the trail
    # never credits a person who wasn't there.
    dashboard_actor: str = "human:dashboard"
    imap_password: str | None = field(default=None, repr=False)
    smtp_password: str | None = field(default=None, repr=False)

    @property
    def real(self) -> bool:
        """Real-mode behaviour: email instead of portals, never a payment. Trial mode is
        real mode against a local test mail server and the fictional household."""
        return self.hearth_mode in ("real", "trial")

    @property
    def trial(self) -> bool:
        return self.hearth_mode == "trial"

    @property
    def household_path(self) -> Path:
        """Real mode: yours (HEARTH_HOUSEHOLD_DIR, or private/household), never the
        fictional one. Sandbox and trial: always the fictional household, whatever
        HEARTH_HOUSEHOLD_DIR says, so switching to the sandbox (to record a demo, say) never
        shows your own household's names and accounts against fake suppliers."""
        if self.hearth_mode == "real":
            return self.household_dir or self.home / "private" / "household"
        return self.home / "fixtures" / "household"

    @property
    def mail_state_path(self) -> Path:
        return self.state_dir / "data" / "mailbox.json"

    @property
    def state_dir(self) -> Path:
        """Where runs, the ledger and outputs live. Real mode keeps them in private/
        (git-ignored), apart from the sandbox, so real household data is never committed
        and never mixed with the fictional household."""
        if self.trial:
            return self.home / "private" / "trial"
        return self.home / "private" if self.real else self.home

    @property
    def auth_server(self) -> str | None:
        """Whose Authentication-Results to trust: your own receiving server's."""
        if self.mail_authserv_id:
            return self.mail_authserv_id.strip().lower()
        return KNOWN_AUTH_SERVERS.get(self.imap_host.strip().lower())

    @property
    def mail_ready(self) -> bool:
        return bool(self.imap_user and self.imap_password)

    @property
    def smtp_ready(self) -> bool:
        return bool(self.smtp_user and self.smtp_password and self.household_email)

    @property
    def preset(self) -> ProviderPreset:
        return PRESETS[self.llm_provider]

    @property
    def inbox_dir(self) -> Path:
        return self.home / "inbox"

    @property
    def out_dir(self) -> Path:
        return self.state_dir / "out"

    @property
    def traces_dir(self) -> Path:
        return self.state_dir / "traces"

    @property
    def config_dir(self) -> Path:
        return self.home / "config"

    @property
    def trap_pack_dir(self) -> Path:
        return self.home / "agentware-trap-pack"

    @property
    def fixtures_dir(self) -> Path:
        return self.home / "fixtures"


def resolve_home(home: Path | None = None) -> Path:
    """The Hearth home folder: an explicit path, else $HEARTH_HOME, else the current folder."""
    if home is not None:
        return Path(home).resolve()
    return Path(os.environ.get("HEARTH_HOME") or Path.cwd()).resolve()


def _choice(name: str, default: str, allowed: frozenset[str] | set[str]) -> str:
    value = (os.environ.get(name) or default).strip().lower()
    if value not in allowed:
        raise ValueError(f"{name}={value!r} is not one of {sorted(allowed)}")
    return value


def _port(name: str, default: int) -> int:
    raw = os.environ.get(name) or str(default)
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a port number") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{name}={port} is out of range")
    return port


def _today(raw: str | None) -> date | None:
    """HEARTH_TODAY pins the date for reproducible demos and replays."""
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ValueError(f"HEARTH_TODAY={raw!r} is not a YYYY-MM-DD date") from exc


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a number") from exc


def _path(root: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else root / p).resolve()


def _actor(raw: str | None) -> str:
    """HEARTH_DASHBOARD_ACTOR: "human:<name>" or "script:<name>" (letters, digits, - _ .)."""
    value = (raw or "").strip()
    if re.fullmatch(r"(human|script):[A-Za-z0-9._-]{1,40}", value):
        return value
    return "human:dashboard"


def load_settings(home: Path | None = None) -> Settings:
    root = resolve_home(home)
    load_dotenv(root / ".env", override=False)
    env = os.environ.get
    faults = frozenset(f.strip() for f in (env("HEARTH_FAULTS") or "").split(",") if f.strip())
    provider = _choice("HEARTH_LLM_PROVIDER", "groq", set(PRESETS))
    preset = PRESETS[provider]
    base_url = (env("HEARTH_LLM_BASE_URL") or preset.base_url or "").rstrip("/") or None
    if provider == "openai_compat" and not base_url:
        raise ValueError("HEARTH_LLM_PROVIDER=openai_compat needs HEARTH_LLM_BASE_URL")
    planner = env("HEARTH_MODEL_PLANNER") or ""
    extractor = env("HEARTH_MODEL_EXTRACTOR") or ""
    mode = _choice("HEARTH_LLM_MODE", "live", LLM_MODES)
    hearth_mode = _choice("HEARTH_MODE", "sandbox", HEARTH_MODES)
    # Real life runs on the real date; a pinned date is only for demos and replays.
    pinned = _today(env("HEARTH_TODAY")) or (REPLAY_DATE if mode == "replay" else None)
    settings = Settings(
        home=root,
        llm_mode=mode,
        llm_provider=provider,
        llm_base_url=base_url,
        model_planner=planner or preset.planner,
        model_extractor=extractor or (planner if not preset.extractor else preset.extractor),
        models_pinned=bool(planner or extractor),
        planner_mode=_choice("HEARTH_PLANNER_MODE", preset.planner_mode, PLANNER_MODES),
        planner_effort=_choice("HEARTH_PLANNER_EFFORT", "medium", EFFORTS),
        extractor_effort=_choice("HEARTH_EXTRACTOR_EFFORT", "low", EFFORTS),
        llm_min_interval_s=_float("HEARTH_LLM_MIN_INTERVAL_S", preset.min_interval_s),
        dashboard_port=_port("HEARTH_DASHBOARD_PORT", 8787),
        sandbox_port=_port("HEARTH_SANDBOX_PORT", 8801),
        faults=faults,
        today=None if hearth_mode in ("real", "trial") else pinned,
        llm_api_key=(env(preset.key_env) if preset.key_env else None) or None,
        approval_secret=env("HEARTH_APPROVAL_SECRET") or None,
        hearth_mode=hearth_mode,
        model_fallback=env("HEARTH_MODEL_FALLBACK") or None,
        household_dir=_path(root, env("HEARTH_HOUSEHOLD_DIR")),
        imap_host=env("HEARTH_IMAP_HOST") or "imap.gmail.com",
        imap_user=env("HEARTH_IMAP_USER") or None,
        imap_folder=env("HEARTH_IMAP_FOLDER") or "INBOX",
        smtp_host=env("HEARTH_SMTP_HOST") or "smtp.gmail.com",
        smtp_port=_port("HEARTH_SMTP_PORT", 465),
        smtp_user=env("HEARTH_SMTP_USER") or env("HEARTH_IMAP_USER") or None,
        household_email=env("HEARTH_HOUSEHOLD_EMAIL")
        or env("HEARTH_SMTP_USER")
        or env("HEARTH_IMAP_USER")
        or None,
        mail_poll_minutes=max(1, int(_float("HEARTH_MAIL_POLL_MINUTES", 10))),
        imap_password=env("HEARTH_IMAP_PASSWORD") or None,
        smtp_password=env("HEARTH_SMTP_PASSWORD") or env("HEARTH_IMAP_PASSWORD") or None,
        imap_port=_port("HEARTH_IMAP_PORT", 993),
        mail_authserv_id=env("HEARTH_MAIL_AUTHSERV_ID") or None,
        dashboard_actor=_actor(env("HEARTH_DASHBOARD_ACTOR")),
    )
    if hearth_mode == "trial":
        settings = replace(
            settings,
            household_dir=None,
            imap_host="127.0.0.1",
            imap_port=_port("HEARTH_TRIAL_IMAP_PORT", 8143),
            imap_user=TRIAL_ADDRESS,
            imap_password=TRIAL_PASSWORD,
            imap_folder="INBOX",
            smtp_host="127.0.0.1",
            smtp_port=_port("HEARTH_TRIAL_SMTP_PORT", 8025),
            smtp_user=TRIAL_ADDRESS,
            smtp_password=TRIAL_PASSWORD,
            household_email=TRIAL_ADDRESS,
            mail_poll_minutes=1,
            mail_authserv_id=TRIAL_AUTH_SERVER,
        )
    return settings


def with_fresh_mail(settings: Settings) -> Settings:
    """Mail settings as .env says now. Lets a running Hearth pick up an app password
    added after start-up, without a restart. Only the mail fields change."""
    if settings.trial:
        return settings
    raw = dotenv_values(settings.home / ".env")

    def val(key: str) -> str | None:
        value = raw.get(key)
        return value.strip() if value and value.strip() else None

    imap_user = val("HEARTH_IMAP_USER") or settings.imap_user
    imap_password = val("HEARTH_IMAP_PASSWORD") or settings.imap_password
    smtp_user = val("HEARTH_SMTP_USER") or imap_user
    return replace(
        settings,
        imap_user=imap_user,
        imap_password=imap_password,
        imap_host=val("HEARTH_IMAP_HOST") or settings.imap_host,
        mail_authserv_id=val("HEARTH_MAIL_AUTHSERV_ID") or settings.mail_authserv_id,
        smtp_host=val("HEARTH_SMTP_HOST") or settings.smtp_host,
        smtp_user=smtp_user,
        smtp_password=val("HEARTH_SMTP_PASSWORD") or imap_password,
        household_email=val("HEARTH_HOUSEHOLD_EMAIL") or smtp_user,
    )


def fallback_models(settings: Settings, model: str) -> list[str]:
    """Models to try, in order, when `model` is down. On Groq the free-tier limits are
    per model, so the planner's and the extractor's models back each other up."""
    candidates = [settings.model_fallback] if settings.model_fallback else []
    candidates += [settings.model_planner, settings.model_extractor]
    out: list[str] = []
    for m in candidates:
        if m and m != model and m not in out:
            out.append(m)
    return out[:1] if not settings.model_fallback else out[:2]
