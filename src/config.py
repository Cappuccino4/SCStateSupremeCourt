"""Runtime settings, read from environment variables.

In GitHub Actions the values come from repository Secrets and Variables (see
.github/workflows/weekly.yml). Locally they come from your shell or an optional
``.env`` file (see .env.example). This project never needs an LLM API key on your own
machine: local runs use ``--mock-llm``, and real summaries are made in GitHub Actions,
where the key lives only as the ``LLM_API_KEY`` GitHub Secret.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-sonnet-5-5"
CHEAP_MODEL = "claude-haiku-5-5"  # documented low-cost fallback, only when LLM_PROVIDER=anthropic

# The weekly job summarizes with any OpenAI-compatible chat API. The default is Gemini's
# free tier (checked 2026-12-16): gemini-3.8-flash is a current free-tier Flash model with a
# long context window, so a 30,000-token opinion fits. gemini-2.5-flash is retired and is
# routed to a different model. Override LLM_MODEL to use another id, including gemini-4-hydrogen.
DEFAULT_LLM_PROVIDER = "openai"
DEFAULT_LLM_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_LLM_MODEL = "gemini-3.8-flash"
# Tried once the primary model's transport retries are exhausted. A smaller free-tier
# Flash model, so a demand spike on gemini-3.8-flash can still produce a summary.
DEFAULT_LLM_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_LLM_REASONING_EFFORT = "low"  # keeps thinking short so the summary fits in MAX_OUTPUT_TOKENS
DEFAULT_LLM_MIN_INTERVAL_SECONDS = 6.0  # about 10 requests a minute, under a typical free-tier cap
MAX_LOOKBACK_DAYS = 120

# Prices in US dollars per million tokens. They are used ONLY for the cost estimate in
# the end-of-run summary. VERIFY THEM against current Anthropic pricing before relying on
# the estimate: https://platform.claude.com/docs/en/about-claude/pricing (prices change).
# "cache_write" is the 5-minute cache-write rate. Haiku 5.5 bills prompts over 100K tokens at
# its higher "long_" rates (the long cache rates are scaled the same way; verify them), and
# estimate_cost applies that tier: a MAX_INPUT_TOKENS_PER_OPINION above about 110,000 can cross
# it on a very long opinion. claude-sonnet-5, claude-opus-5, and claude-opus-4-8 are listed
# because the server-side refusal fallback can hand a declined request to them.
MODEL_PRICING: dict[str, dict[str, float]] = {
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
    "claude-sonnet-5": {"input": 2.00, "output": 10.00, "cache_read": 0.20, "cache_write": 2.50},
    "claude-haiku-5-5": {
        "input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125,
        "long_prompt_threshold": 100_000,
        "long_input": 0.50, "long_output": 2.50, "long_cache_read": 0.05, "long_cache_write": 0.625,
    },  # fmt: skip
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    "claude-opus-5": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_write": 6.25},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_write": 6.25},
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20, "cache_write": 10.00},
    # Free tier: the estimate is $0. Requests past the free quota are billed; the run log says so.
    "gemini-3.8-flash": {"input": 0.0, "output": 0.0},
    "gemini-3.5-flash-lite": {"input": 0.0, "output": 0.0},
}

# Request features each model accepts. A model not listed here gets DEFAULT_PROFILE
# (no `effort`, no server-side refusal fallback), which every current model accepts; the
# run log warns that SUMMARY_EFFORT is then not sent (the API's own default applies).
MODEL_PROFILES: dict[str, dict[str, bool]] = {
    "claude-sonnet-5-5": {"effort": True, "refusal_fallback": True},
    "claude-opus-5-5": {"effort": True, "refusal_fallback": True},
    "claude-haiku-5-5": {"effort": True, "refusal_fallback": False},  # Haiku 5.5 has no server-side fallback
    "claude-sonnet-5": {"effort": True, "refusal_fallback": False},  # itself Sonnet 5.5's fallback model
    "claude-opus-5": {"effort": True, "refusal_fallback": True},
    "claude-fable-5-2": {"effort": True, "refusal_fallback": True},
}
DEFAULT_PROFILE: dict[str, bool] = {"effort": False, "refusal_fallback": False}
REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"

VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_SOURCES = ("courtlistener", "sccourts")

# Secrets that are ignored if they appear in a local .env file. API keys belong only in
# GitHub Secrets, and Buttondown sending happens only in GitHub Actions. Local previews
# use --mock-llm and need no key.
_DOTENV_FORBIDDEN = ("ANTHROPIC_API_KEY", "LLM_API_KEY", "BUTTONDOWN_API_KEY")

_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.\-]{2,80}")
_FORCE_INCLUDE = re.compile(r"^(?:(SC|COA):)?(\d{3,6})$", re.IGNORECASE)
_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "minimal", "none", "off")


class ConfigError(ValueError):
    """A setting has an invalid value. The message names the variable."""


def model_profile(model: str) -> dict[str, bool]:
    return MODEL_PROFILES.get(model, DEFAULT_PROFILE)


EFFORT_NOT_SENT = "API default (SUMMARY_EFFORT not sent)"


def effort_label(model: str, effort: str) -> str:
    """The effort a request to ``model`` really uses: SUMMARY_EFFORT, or the API's default when it is not sent."""
    return effort if model_profile(model).get("effort") else EFFORT_NOT_SENT


def model_pricing(model: str | None) -> dict[str, float] | None:
    return MODEL_PRICING.get(model or "")


@dataclass(frozen=True)
class Settings:
    source: str = "courtlistener"
    courtlistener_api_token: str | None = field(default=None, repr=False)
    anthropic_api_key_present: bool = False
    buttondown_api_key: str | None = field(default=None, repr=False)
    llm_provider: str = DEFAULT_LLM_PROVIDER
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_model: str = DEFAULT_LLM_MODEL
    llm_fallback_model: str = DEFAULT_LLM_FALLBACK_MODEL
    llm_api_key: str | None = field(default=None, repr=False)
    llm_reasoning_effort: str = DEFAULT_LLM_REASONING_EFFORT
    llm_min_interval_seconds: float = DEFAULT_LLM_MIN_INTERVAL_SECONDS
    force_include: tuple[str, ...] = ()
    claude_model: str = DEFAULT_MODEL
    claude_effort: str = "low"
    refusal_fallback: bool = True
    max_output_tokens: int = 4000
    max_input_tokens_per_opinion: int = 30000
    max_opinions_per_run: int = 25
    auto_send: bool = False
    include_supreme_court: bool = True
    include_court_of_appeals: bool = True
    include_orders: bool = True
    lookback_days: int = 10
    max_attempts_per_item: int = 2
    contact_email: str | None = None
    buttondown_test_recipients: tuple[str, ...] = ()
    state_file: str = "data/processed.json"
    output_dir: str = "output"
    summary_cache_dir: str = ".cache/summaries"
    request_delay_seconds: float = 2.0
    log_level: str = "INFO"
    repository: str | None = None  # GITHUB_REPOSITORY, e.g. "owner/sc-advance-sheet-digest"
    in_actions: bool = False  # GITHUB_ACTIONS == "true"

    def with_overrides(self, **changes) -> Settings:
        """Copy with some fields replaced (used for CLI flags). None values are ignored."""
        return replace(self, **{k: v for k, v in changes.items() if v is not None})

    def describe(self) -> list[tuple[str, str]]:
        """Non-secret settings for the run log. Secrets show only whether they are set."""
        return [
            ("SOURCE", self.source),
            ("COURTLISTENER_API_TOKEN", "set" if self.courtlistener_api_token else "not set"),
            ("LLM_PROVIDER", self.llm_provider),
            ("LLM_BASE_URL", self.llm_base_url),
            ("LLM_MODEL", self.llm_model),
            ("LLM_FALLBACK_MODEL", self.llm_fallback_model or "none"),
            ("LLM_API_KEY", "set" if self.llm_api_key else "not set"),
            ("LLM_REASONING_EFFORT", self.llm_reasoning_effort or "not sent"),
            ("LLM_MIN_INTERVAL_SECONDS", str(self.llm_min_interval_seconds)),
            ("ANTHROPIC_API_KEY", "set" if self.anthropic_api_key_present else "not set"),
            ("BUTTONDOWN_API_KEY", "set" if self.buttondown_api_key else "not set"),
            ("CLAUDE_MODEL", self.claude_model),
            ("SUMMARY_EFFORT", self.claude_effort),
            ("SUMMARY_REFUSAL_FALLBACK", _onoff(self.refusal_fallback)),
            ("MAX_OUTPUT_TOKENS", str(self.max_output_tokens)),
            ("MAX_INPUT_TOKENS_PER_OPINION", str(self.max_input_tokens_per_opinion)),
            ("MAX_OPINIONS_PER_RUN", str(self.max_opinions_per_run)),
            ("AUTO_SEND", _onoff(self.auto_send)),
            ("INCLUDE_SUPREME_COURT", _onoff(self.include_supreme_court)),
            ("INCLUDE_COURT_OF_APPEALS", _onoff(self.include_court_of_appeals)),
            ("INCLUDE_ORDERS", _onoff(self.include_orders)),
            ("LOOKBACK_DAYS", str(self.lookback_days)),
            ("FORCE_INCLUDE", ", ".join(self.force_include) if self.force_include else "none"),
            ("MAX_ATTEMPTS_PER_ITEM", str(self.max_attempts_per_item)),
            ("CONTACT_EMAIL", "set" if self.contact_email else "not set"),
            ("BUTTONDOWN_TEST_RECIPIENTS", f"{len(self.buttondown_test_recipients)} address(es)"),
            ("STATE_FILE", self.state_file),
            ("OUTPUT_DIR", self.output_dir),
        ]

    def uses_anthropic(self) -> bool:
        """True when this run summarizes with Claude (LLM_PROVIDER=anthropic)."""
        return self.llm_provider == "anthropic"

    @property
    def summary_model(self) -> str:
        """The model this run asks for: Claude's, or the OpenAI-compatible model's."""
        return self.claude_model if self.uses_anthropic() else self.llm_model

    def summary_effort_text(self) -> str:
        """What the run log calls the effort: Claude's, or the OpenAI-compatible reasoning effort."""
        if self.uses_anthropic():
            return effort_label(self.claude_model, self.claude_effort)
        return self.llm_reasoning_effort or "not sent"


def _onoff(value: bool) -> str:
    # "on"/"off" rather than "true"/"false": if a user stores a setting such as
    # AUTO_SEND as a GitHub *Secret*, GitHub masks that value ("false") everywhere in
    # the log, so printing true/false would turn into "***".
    return "on" if value else "off"


def parse_bool(name: str, value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{name} must be true or false (got {value!r})")


def parse_int(name: str, value: str | None, default: int, lo: int, hi: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        n = int(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a whole number (got {value!r})") from None
    if not lo <= n <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {n})")
    return n


def parse_float(name: str, value: str | None, default: float, lo: float, hi: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        x = float(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a number (got {value!r})") from None
    if not lo <= x <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {x})")
    return x


def _clean(value: str | None) -> str | None:
    """GitHub passes unset secrets/variables as empty strings; treat those as unset."""
    if value is None:
        return None
    value = value.strip()
    return value or None


def _read_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError:  # python-dotenv is in requirements.txt; tolerate its absence
        return {}
    values = {k: v for k, v in dotenv_values(path).items() if v is not None}
    for secret in _DOTENV_FORBIDDEN:
        if values.pop(secret, None):
            log.warning(
                "%s was found in %s and was IGNORED. Remove it from that file: this project "
                "never needs it on your computer (it belongs only in GitHub Secrets).",
                secret,
                path,
            )
    return values


def parse_force_include(value: str | None) -> tuple[str, ...]:
    """Opinion numbers to force into the catch-up window: ``28353`` or ``SC:28353``, comma-separated.

    A bare number matches that opinion in either court. ``SC:`` or ``COA:`` limits it to one court.
    Duplicates are dropped. An empty value means "include nothing extra".
    """
    if value is None or not value.strip():
        return ()
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[,;\s]+", value.strip()):
        if not raw:
            continue
        match = _FORCE_INCLUDE.fullmatch(raw)
        if not match:
            raise ConfigError(
                f"FORCE_INCLUDE has an invalid opinion number {raw!r}. "
                "Use numbers like 28353 or SC:28353, separated by commas."
            )
        court, number = match.group(1), match.group(2)
        token = f"{court.upper()}:{number}" if court else number
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    return tuple(tokens)


def _model_id(name: str, value: str) -> str:
    if not _MODEL_ID.fullmatch(value):
        raise ConfigError(f"{name} does not look like a model id (got {value!r})")
    return value


def _https_base_url(name: str, value: str) -> str:
    value = value.rstrip("/")
    parts = urlsplit(value)
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        raise ConfigError(f"{name} must be an https URL with no user or password (got {value!r})")
    return value


def load_settings(env: Mapping[str, str] | None = None, dotenv_path: str | Path | None = ".env") -> Settings:
    """Build Settings from the environment (plus an optional .env file for local runs).

    Process environment variables win over .env values. Raises ConfigError on bad values.
    """
    if env is None:
        merged: dict[str, str] = {}
        if dotenv_path:
            merged.update(_read_dotenv(Path(dotenv_path)))
        merged.update(os.environ)
        env = merged

    def get(name: str) -> str | None:
        return _clean(env.get(name))

    source = (get("SOURCE") or "courtlistener").lower()
    if source not in VALID_SOURCES:
        raise ConfigError(f"SOURCE must be one of {', '.join(VALID_SOURCES)} (got {source!r})")

    model = _model_id("CLAUDE_MODEL", get("CLAUDE_MODEL") or DEFAULT_MODEL)
    llm_model = _model_id("LLM_MODEL", get("LLM_MODEL") or DEFAULT_LLM_MODEL)
    fallback_raw = get("LLM_FALLBACK_MODEL")
    if fallback_raw is None:
        llm_fallback = DEFAULT_LLM_FALLBACK_MODEL
    elif fallback_raw.lower() in ("none", "off"):
        llm_fallback = ""
    else:
        llm_fallback = _model_id("LLM_FALLBACK_MODEL", fallback_raw)

    provider = (get("LLM_PROVIDER") or DEFAULT_LLM_PROVIDER).lower()
    if provider not in ("openai", "anthropic"):
        raise ConfigError(f"LLM_PROVIDER must be openai or anthropic (got {provider!r})")

    reasoning = (get("LLM_REASONING_EFFORT") or DEFAULT_LLM_REASONING_EFFORT).lower()
    if reasoning not in _REASONING_EFFORTS:
        raise ConfigError(
            f"LLM_REASONING_EFFORT must be one of {', '.join(_REASONING_EFFORTS)} (got {reasoning!r})"
        )
    if reasoning in ("none", "off"):
        reasoning = ""

    effort = (get("SUMMARY_EFFORT") or "low").lower()
    if effort not in VALID_EFFORTS:
        raise ConfigError(f"SUMMARY_EFFORT must be one of {', '.join(VALID_EFFORTS)} (got {effort!r})")

    recipients_raw = get("BUTTONDOWN_TEST_RECIPIENTS") or ""
    recipients = tuple(r.strip() for r in re.split(r"[,;\s]+", recipients_raw) if r.strip())
    for r in recipients:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", r):
            raise ConfigError(f"BUTTONDOWN_TEST_RECIPIENTS contains an invalid email address: {r!r}")

    contact = get("CONTACT_EMAIL")
    if contact and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", contact):
        raise ConfigError(f"CONTACT_EMAIL is not a valid email address (got {contact!r})")

    return Settings(
        source=source,
        courtlistener_api_token=get("COURTLISTENER_API_TOKEN"),
        anthropic_api_key_present=bool(get("ANTHROPIC_API_KEY")),
        buttondown_api_key=get("BUTTONDOWN_API_KEY"),
        llm_provider=provider,
        llm_base_url=_https_base_url("LLM_BASE_URL", get("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL),
        llm_model=llm_model,
        llm_fallback_model=llm_fallback,
        llm_api_key=get("LLM_API_KEY"),
        llm_reasoning_effort=reasoning,
        llm_min_interval_seconds=parse_float(
            "LLM_MIN_INTERVAL_SECONDS", get("LLM_MIN_INTERVAL_SECONDS"), DEFAULT_LLM_MIN_INTERVAL_SECONDS, 0.0, 120.0
        ),
        force_include=parse_force_include(get("FORCE_INCLUDE")),
        claude_model=model,
        claude_effort=effort,
        refusal_fallback=parse_bool("SUMMARY_REFUSAL_FALLBACK", get("SUMMARY_REFUSAL_FALLBACK"), True),
        max_output_tokens=parse_int("MAX_OUTPUT_TOKENS", get("MAX_OUTPUT_TOKENS"), 4000, 1000, 16000),
        max_input_tokens_per_opinion=parse_int(
            "MAX_INPUT_TOKENS_PER_OPINION", get("MAX_INPUT_TOKENS_PER_OPINION"), 30000, 2000, 150000
        ),
        max_opinions_per_run=parse_int("MAX_OPINIONS_PER_RUN", get("MAX_OPINIONS_PER_RUN"), 25, 1, 200),
        auto_send=parse_bool("AUTO_SEND", get("AUTO_SEND"), False),
        include_supreme_court=parse_bool("INCLUDE_SUPREME_COURT", get("INCLUDE_SUPREME_COURT"), True),
        include_court_of_appeals=parse_bool("INCLUDE_COURT_OF_APPEALS", get("INCLUDE_COURT_OF_APPEALS"), True),
        include_orders=parse_bool("INCLUDE_ORDERS", get("INCLUDE_ORDERS"), True),
        lookback_days=parse_int("LOOKBACK_DAYS", get("LOOKBACK_DAYS"), 10, 1, MAX_LOOKBACK_DAYS),
        max_attempts_per_item=parse_int("MAX_ATTEMPTS_PER_ITEM", get("MAX_ATTEMPTS_PER_ITEM"), 2, 1, 5),
        contact_email=contact,
        buttondown_test_recipients=recipients,
        state_file=get("STATE_FILE") or "data/processed.json",
        output_dir=get("OUTPUT_DIR") or "output",
        summary_cache_dir=get("SUMMARY_CACHE_DIR") or ".cache/summaries",
        request_delay_seconds=parse_float("REQUEST_DELAY_SECONDS", get("REQUEST_DELAY_SECONDS"), 2.0, 0.0, 60.0),
        log_level=(get("LOG_LEVEL") or "INFO").upper(),
        repository=get("GITHUB_REPOSITORY"),
        in_actions=(get("GITHUB_ACTIONS") or "").lower() == "true",
    )


def user_agent(settings: Settings) -> str:
    """Identifying User-Agent for every outbound request, with a way to reach the operator."""
    details = []
    if settings.repository:
        details.append(f"+https://github.com/{settings.repository}")
    if settings.contact_email:
        details.append(settings.contact_email)
    if not details:
        details.append("weekly newsletter tool")
    return f"SC-Advance-Sheet-Digest/{__version__} ({'; '.join(details)})"
