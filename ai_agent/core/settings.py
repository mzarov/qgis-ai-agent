import hashlib
from dataclasses import fields
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from qgis.core import QgsSettings

from ai_agent.config import geocoder, personal
from ai_agent.core import credentials

SETTINGS_PREFIX = "ai_agent"
CREDENTIAL_SCOPE_PREFIX = "api_key:"

DEFAULT_API_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-6-luna"
DIALECT_AUTO = "auto"
AUTH_TYPE_BEARER = "Bearer"
AUTH_TYPE_OAUTH = "OAuth"
GEOCODER_DISABLED = geocoder.GEOCODER_DISABLED
GEOCODER_PHOTON = geocoder.GEOCODER_PHOTON
GEOCODER_NOMINATIM = geocoder.GEOCODER_NOMINATIM
GEOCODER_PHOTON_URL = geocoder.GEOCODER_PHOTON_URL

FALSE_WORDS = ("false", "0", "no", "off")
TRUE_WORDS = ("true", "1", "yes", "on")
SCOPE_KEY_LENGTH = 24


def _read(key: str, default: str) -> str:
    value = QgsSettings().value(f"{SETTINGS_PREFIX}/{key}", default, type=str)
    return value if isinstance(value, str) and value else default


def _write(key: str, value: str) -> None:
    settings = QgsSettings()
    settings.setValue(f"{SETTINGS_PREFIX}/{key}", value)
    settings.sync()


def _stored(key: str) -> Any:
    return QgsSettings().value(f"{SETTINGS_PREFIX}/{key}")


def _read_flag(key: str, default: bool, opt_in: bool = False) -> bool:
    stored = _stored(key)
    if stored is None:
        return default
    word = str(stored).strip().lower()
    return word in TRUE_WORDS if opt_in else word not in FALSE_WORDS


def _write_flag(key: str, value: bool) -> None:
    _write(key, "true" if value else "false")


def _read_count(key: str, default: int = 0) -> int:
    stored = _stored(key)
    if stored is None:
        return default
    try:
        return max(0, int(stored))
    except (TypeError, ValueError):
        return default


def _write_count(key: str, value: int) -> None:
    _write(key, str(max(0, int(value or 0))))


def _read_capability(name: str, url: str, model: str | None, dialect: str | None) -> bool | None:
    stored = _stored(f"{name}/{_capability_settings_key(url, model, dialect)}")
    return None if stored is None else str(stored).strip().lower() not in FALSE_WORDS


def _write_capability(name: str, value: bool, url: str, model: str | None, dialect: str | None) -> None:
    _write_flag(f"{name}/{_capability_settings_key(url, model, dialect)}", value)


def _endpoint(url: str | None) -> str:
    return (url if url is not None else get_api_url()) or ""


def get_api_url() -> str:
    return _read("api_url", DEFAULT_API_URL)


def set_api_url(value: str | None) -> None:
    _write("api_url", value or DEFAULT_API_URL)


def get_model() -> str:
    return _read("model", DEFAULT_MODEL)


def set_model(value: str | None) -> None:
    _write("model", value or DEFAULT_MODEL)


def has_saved_model() -> bool:
    return all(str(_stored(key) or "").strip() for key in ("api_url", "model"))


def get_dialect() -> str:
    return _read("api_dialect", DIALECT_AUTO)


def set_dialect(value: str | None) -> None:
    _write("api_dialect", value or DIALECT_AUTO)


def get_auth_type() -> str:
    return _read("auth_type", AUTH_TYPE_BEARER)


def set_auth_type(value: str | None) -> None:
    _write("auth_type", value or AUTH_TYPE_BEARER)


HISTORY_DAYS = (7, 30, 0)


def get_history_days() -> int:
    days = _read_count("history_days", 0)
    return days if days in HISTORY_DAYS else 0


def set_history_days(days: int) -> None:
    _write_count("history_days", days if days in HISTORY_DAYS else 0)


def get_disabled_skills() -> list[str]:
    raw = _read("disabled_skills", "")
    return sorted({name.strip() for name in raw.split(",") if name.strip()})


def set_disabled_skills(names: list[str]) -> None:
    _write("disabled_skills", ",".join(sorted({name.strip() for name in names if name.strip()})))


# Reset never touches the connection, headers, keys, consents, the user's own words or skills.
RESET_KEYS = (
    "auto_apply",
    "connectors/disabled",
    "context_window",
    "disabled_skills",
    "geocoder_provider",
    "history_days",
    "max_steps",
    "reasoning_enabled",
    "thinking_budget",
    "token_budget",
    "tool_timeout",
    "verify_after_apply",
    "work_mode",
    "write_run_journal",
)
PERSONAL_WORDS = ("name", "role", "about")


def reset_preferences() -> None:
    settings = QgsSettings()
    for key in RESET_KEYS:
        settings.remove(f"{SETTINGS_PREFIX}/{key}")
    for field in fields(personal.Profile):
        if field.name not in PERSONAL_WORDS:
            settings.remove(f"{personal.PREFIX}/{field.name}")
    settings.sync()


def get_extra_headers() -> str:
    return _read("extra_headers", "")


def set_extra_headers(text: str) -> None:
    _write("extra_headers", (text or "").strip())


def get_verify_ssl(url: str | None = None) -> bool:
    return _read_flag(f"verify_ssl/{_url_settings_key(_endpoint(url))}", True)


def set_verify_ssl(value: bool, url: str | None = None) -> None:
    _write_flag(f"verify_ssl/{_url_settings_key(_endpoint(url))}", value)


def get_data_sharing_consent(url: str | None = None) -> bool:
    return _read_flag(f"data_sharing_consent/{_url_settings_key(_endpoint(url))}", False, opt_in=True)


def set_data_sharing_consent(value: bool, url: str | None = None) -> None:
    _write_flag(f"data_sharing_consent/{_url_settings_key(_endpoint(url))}", value)


def get_geocoder_provider() -> str:
    return geocoder.get_provider()


def set_geocoder_provider(value: str | None) -> None:
    geocoder.set_provider(value)


def get_custom_nominatim_url() -> str:
    return geocoder.get_custom_url()


def set_custom_nominatim_url(value: str | None) -> None:
    geocoder.set_custom_url(value)


DEFAULT_TOKEN_BUDGET = 300000
MAX_CUSTOM_INSTRUCTIONS = 2000
WORK_MODE_ASK = "ask"
WORK_MODE_AUTO = "auto"
WORK_MODE_PLAN = "plan"
WORK_MODES = (WORK_MODE_ASK, WORK_MODE_AUTO, WORK_MODE_PLAN)


def get_token_budget() -> int:
    return _read_count("token_budget", DEFAULT_TOKEN_BUDGET)


def set_token_budget(value: int) -> None:
    _write_count("token_budget", value)


def get_write_run_journal() -> bool:
    return _read_flag("write_run_journal", False)


def set_write_run_journal(value: bool) -> None:
    _write_flag("write_run_journal", value)


def get_verify_after_apply() -> bool:
    return _read_flag("verify_after_apply", True)


def set_verify_after_apply(value: bool) -> None:
    _write_flag("verify_after_apply", value)


def get_thinking_budget() -> int:
    return _read_count("thinking_budget")


def set_thinking_budget(
    value: int, url: str | None = None, model: str | None = None, dialect: str | None = None
) -> None:
    if value != get_thinking_budget():
        _forget_thinking_refusal(url, model, dialect)
    _write_count("thinking_budget", value)


def get_reasoning_enabled() -> bool:
    return _read_flag("reasoning_enabled", False, opt_in=True)


def set_reasoning_enabled(
    value: bool, url: str | None = None, model: str | None = None, dialect: str | None = None
) -> None:
    if value and not get_reasoning_enabled():
        _forget_thinking_refusal(url, model, dialect)
    _write_flag("reasoning_enabled", value)


def _forget_thinking_refusal(url: str | None, model: str | None, dialect: str | None) -> None:
    QgsSettings().remove(
        f"{SETTINGS_PREFIX}/supports_thinking/{_capability_settings_key(_endpoint(url), model, dialect)}"
    )


def get_custom_instructions() -> str:
    stored = _stored("custom_instructions")
    return stored.strip()[:MAX_CUSTOM_INSTRUCTIONS] if isinstance(stored, str) else ""


def set_custom_instructions(text: str) -> None:
    _write("custom_instructions", (text or "").strip()[:MAX_CUSTOM_INSTRUCTIONS])


def get_work_mode() -> str:
    stored = _stored("work_mode")
    return stored if isinstance(stored, str) and stored in WORK_MODES else WORK_MODE_ASK


def set_work_mode(mode: str) -> None:
    _write("work_mode", mode if mode in WORK_MODES else WORK_MODE_ASK)


def get_planning() -> bool:
    return get_work_mode() == WORK_MODE_PLAN


def get_auto_apply() -> bool:
    return get_work_mode() == WORK_MODE_AUTO


def get_context_window() -> int:
    return _read_count("context_window")


def set_context_window(tokens: int) -> None:
    _write_count("context_window", tokens)


CAPABILITIES = (
    "supports_images",
    "supports_thinking",
    "supports_streaming",
    "supports_tools",
    "needs_responses",
    "context_detected",
)


def get_supports_images(url: str, model: str | None = None, dialect: str | None = None) -> bool | None:
    return _read_capability("supports_images", url, model, dialect)


def set_supports_images(url: str, value: bool, model: str | None = None, dialect: str | None = None) -> None:
    _write_capability("supports_images", value, url, model, dialect)


def get_supports_thinking(url: str, model: str | None = None, dialect: str | None = None) -> bool | None:
    return _read_capability("supports_thinking", url, model, dialect)


def set_supports_thinking(url: str, value: bool, model: str | None = None, dialect: str | None = None) -> None:
    _write_capability("supports_thinking", value, url, model, dialect)


def get_supports_streaming(url: str, model: str | None = None, dialect: str | None = None) -> bool | None:
    return _read_capability("supports_streaming", url, model, dialect)


def set_supports_streaming(url: str, value: bool, model: str | None = None, dialect: str | None = None) -> None:
    _write_capability("supports_streaming", value, url, model, dialect)


def get_supports_tools(url: str, model: str | None = None, dialect: str | None = None) -> bool | None:
    return _read_capability("supports_tools", url, model, dialect)


def set_supports_tools(url: str, value: bool, model: str | None = None, dialect: str | None = None) -> None:
    _write_capability("supports_tools", value, url, model, dialect)


def get_needs_responses(url: str, model: str | None = None, dialect: str | None = None) -> bool | None:
    return _read_capability("needs_responses", url, model, dialect)


def set_needs_responses(url: str, value: bool, model: str | None = None, dialect: str | None = None) -> None:
    _write_capability("needs_responses", value, url, model, dialect)


def get_detected_context_window(url: str, model: str | None = None, dialect: str | None = None) -> int:
    return _read_count(f"context_detected/{_capability_settings_key(url, model, dialect)}")


def set_detected_context_window(tokens: int, url: str, model: str | None = None, dialect: str | None = None) -> None:
    _write_count(f"context_detected/{_capability_settings_key(url, model, dialect)}", tokens)


def reset_capabilities(url: str, model: str | None = None, dialect: str | None = None) -> None:
    settings = QgsSettings()
    key = _capability_settings_key(url, model, dialect)
    for capability in CAPABILITIES:
        settings.remove(f"{SETTINGS_PREFIX}/{capability}/{key}")
    settings.sync()


# Keys live in the QGIS authentication database, never here.
def get_api_key(url: str | None = None, dialect: str | None = None) -> str:
    endpoint = _endpoint(url)
    return credentials.read(_credential_account(endpoint, dialect))


def set_api_key(value: str, url: str | None = None, dialect: str | None = None) -> None:
    endpoint = _endpoint(url)
    secret = (value or "").strip()
    if not secret:
        delete_api_key(endpoint, dialect)
        return
    credentials.write(_credential_account(endpoint, dialect), secret)


def delete_api_key(url: str | None = None, dialect: str | None = None) -> None:
    endpoint = _endpoint(url)
    credentials.remove(_credential_account(endpoint, dialect))


def get_credential_store_error() -> str:
    return credentials.last_error()


def credential_store_failure_message() -> str:
    return credentials.failure_message()


def _url_settings_key(url: str) -> str:
    normalized = _normalized_url(url)
    return _scope_digest(normalized)


def _capability_settings_key(url: str, model: str | None, dialect: str | None) -> str:
    scope = "\n".join(
        (
            _normalized_url(url),
            (model if model is not None else get_model()).strip(),
            _resolved_dialect(url, dialect),
        )
    )
    return _scope_digest(scope)


def _credential_account(url: str, dialect: str | None) -> str:
    scope = "\n".join((_normalized_url(url), _resolved_dialect(url, dialect)))
    return CREDENTIAL_SCOPE_PREFIX + _scope_digest(scope)


def _scope_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8"), usedforsecurity=False).hexdigest()[:SCOPE_KEY_LENGTH]


def _normalized_url(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    if not parsed.scheme or not parsed.netloc:
        return raw
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), parsed.query, ""))


def _resolved_dialect(url: str, dialect: str | None) -> str:
    from ai_agent.core.llm.dialects import resolve

    return resolve(url, dialect if dialect is not None else get_dialect())
