import json
from typing import Any

from ai_agent.config.search import SEARCH_SERPER, get_key, get_provider
from ai_agent.qgis_tools.web.http import StatusFailure, post_json

ENDPOINT = "https://google.serper.dev/search"
# One search is one request the engine answers in a few seconds.
TIMEOUT_MS = 20_000
KEY_REFUSED = (401, 403)
MAX_SAID_CHARS = 200
SETTINGS_PAGE = "Settings → Web search"
NO_KEY = f"Serper is chosen for web search, but no key is stored. Ask the user to enter one in {SETTINGS_PAGE}."
BAD_KEY = f"Serper refused the search key. Ask the user to check it in {SETTINGS_PAGE}; searching again will not help."
REFUSED = "Serper refused the search: {said} Do not search again in this run; tell the user."
FAILED = "Serper did not answer the search: {reason}"


def is_chosen() -> bool:
    return get_provider() == SEARCH_SERPER


def search(query: str, limit: int, *, epoch: int) -> list[dict[str, str]]:
    key = get_key()
    if not key:
        raise ValueError(NO_KEY)
    try:
        answer = post_json(ENDPOINT, {"q": query, "num": limit}, {"X-API-KEY": key}, epoch=epoch, timeout_ms=TIMEOUT_MS)
    except StatusFailure as failure:
        if failure.status in KEY_REFUSED:
            raise ValueError(BAD_KEY) from None
        said = _said(failure.body)
        raise ValueError(REFUSED.format(said=said) if said else FAILED.format(reason=failure)) from None
    except ValueError as failure:
        raise ValueError(FAILED.format(reason=failure)) from None
    return parse(answer, limit)


def parse(body: str, limit: int) -> list[dict[str, str]]:
    found = _json(body).get("organic")
    results = []
    for item in found if isinstance(found, list) else []:
        if isinstance(item, dict) and item.get("link"):
            results.append(_result(item))
    return results[:limit]


def _result(item: dict[str, Any]) -> dict[str, str]:
    return {
        "title": str(item.get("title") or ""),
        "url": str(item.get("link")),
        "snippet": " ".join(str(item.get("snippet") or "").split()),
    }


def _said(body: str) -> str:
    message = _json(body).get("message")
    text = " ".join(message.split()) if isinstance(message, str) else ""
    return f"{text[:MAX_SAID_CHARS].rstrip('.')}." if text else ""


def _json(body: str) -> dict[str, Any]:
    try:
        raw = json.loads(body or "{}")
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}
