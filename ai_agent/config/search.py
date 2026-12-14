from qgis.core import QgsSettings

from ai_agent.config import credentials

SETTINGS_KEY = "ai_agent/search_provider"
SEARCH_BUILT_IN = "built_in"
SEARCH_SERPER = "serper"
DEFAULT_PROVIDER = SEARCH_BUILT_IN
ALLOWED_PROVIDERS = {SEARCH_BUILT_IN, SEARCH_SERPER}
KEY_SCOPE = "search_key:serper"


def get_provider() -> str:
    value = QgsSettings().value(SETTINGS_KEY, DEFAULT_PROVIDER, type=str)
    return value if isinstance(value, str) and value in ALLOWED_PROVIDERS else DEFAULT_PROVIDER


def set_provider(value: str | None) -> None:
    settings = QgsSettings()
    settings.setValue(SETTINGS_KEY, value if value in ALLOWED_PROVIDERS else DEFAULT_PROVIDER)
    settings.sync()


def get_key() -> str:
    return credentials.read(KEY_SCOPE)


def set_key(value: str | None) -> None:
    secret = (value or "").strip()
    if secret:
        credentials.write(KEY_SCOPE, secret)
    else:
        credentials.remove(KEY_SCOPE)
