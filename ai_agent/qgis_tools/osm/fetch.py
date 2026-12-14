import html
import re
import time
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode, urlsplit

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtNetwork import QNetworkRequest

from ai_agent.qgis_tools.common.network import Answer, send
from ai_agent.qgis_tools.osm.overpass import QUERY_TIMEOUT_SEC

CONTENT_TYPE = "application/x-www-form-urlencoded"
USER_AGENT = "AI Agent (QGIS plugin; https://github.com/mzarov/qgis-ai-agent)"
EMPTY_MARKERS = ("<osm", "</osm>")
MAX_BYTES = 80 * 1024 * 1024
TOO_BIG = (
    "Overpass returned more than the limit of {limit} MB. "
    "Narrow the territory down or make value more specific, otherwise QGIS will choke on it."
)
# Overpass answers 200 even when a query breaks off: a remark marks the data incomplete.
REMARK = re.compile(r"<remark>(.*?)</remark>", re.DOTALL)
MAX_REMARK_CHARS = 300
# A server that could not take the query, as opposed to a query it could not run; osm3s_ is its own database.
BUSY_MARKERS = ("too busy", "timed out", "timeout", "rate_limited", "load too high", "at capacity", "osm3s_", "banned")
BUSY_STATUS = 429
# A server that says it is full: the same query may pass a little later.
FULL_MARKERS = ("too busy", "rate_limited", "load too high", "at capacity")
FULL_STATUSES = frozenset({429, 502, 503, 504})
CLIENT_ERROR = 400
SERVER_ERROR = 500
REFUSAL = re.compile(r"<strong[^>]*>\s*Error\s*</strong>\s*:\s*(.*?)</p>", re.DOTALL | re.IGNORECASE)
LOG_TAG = "AI Agent"
MIRRORS_FAILED_TOO = "Tried as well, and did not answer either: {hosts}."
REFUSED = "Overpass refused the query: {said} Fix the query; sending it again unchanged will not help."
NOT_OSM = (
    "Overpass returned something that is not OSM data: {said} "
    "That usually means a broken query or an overloaded service."
)
SERVER_FAILED = (
    "Overpass did not answer the query, and the fault is the server's, not the query's: {said} "
    "Do not rewrite the query; retry later."
)
NO_ANSWER = "timed out after {seconds} s without an answer"
# Overpass is silent while a query waits for a slot and runs, and QGIS drops a reply quiet for a minute.
QUIET_SECONDS = QUERY_TIMEOUT_SEC + 45
# A full server asks for the query again after a growing pause.
RETRY_PAUSES_S = (5.0, 15.0, 30.0)
POLL_S = 0.25
SLEEP = time.sleep
BROKEN_OFF = (
    "Overpass broke the query off and returned only part of the data, so nothing was loaded. It said: {remark} "
    "Narrow the territory down or make the query lighter; if the service is busy, retry later."
)


class Unanswered(ValueError):
    pass


class Full(Unanswered):
    pass


def fetch_anywhere(query: str, urls: tuple[str, ...], feedback: Any = None) -> str:
    # Without a feedback this is the main thread's fallback, which must not sleep.
    pauses = RETRY_PAUSES_S if feedback is not None else ()
    for pause in (*pauses, None):
        text, failures = _asked_around(query, urls, feedback)
        if text is not None:
            return text
        if pause is None or not any(isinstance(failure, Full) for failure in failures):
            break
        _wait(pause, feedback)
        if _cancelled(feedback):
            break
    if len(failures) > 1:
        mirrors = ", ".join(_host(url) for url in urls[1 : len(failures)])
        raise ValueError(f"{failures[0]} {MIRRORS_FAILED_TOO.format(hosts=mirrors)}")
    raise failures[0]


def _asked_around(query: str, urls: tuple[str, ...], feedback: Any) -> tuple[str | None, list[Unanswered]]:
    failures: list[Unanswered] = []
    for url in urls:
        try:
            return fetch(query, url, feedback), failures
        except Unanswered as failure:
            failures.append(failure)
            if _cancelled(feedback):
                break
            QgsMessageLog.logMessage(f"Overpass at {_host(url)} did not answer.", LOG_TAG, Qgis.MessageLevel.Warning)
    return None, failures


def _wait(seconds: float, feedback: Any) -> None:
    waited = 0.0
    while waited < seconds and not _cancelled(feedback):
        SLEEP(POLL_S)
        waited += POLL_S


def fetch(query: str, url: str, feedback: Any = None) -> str:
    # Safe off the main thread: the address comes from the caller, nothing here reads the settings.
    request = QNetworkRequest(QUrl(url))
    request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, CONTENT_TYPE)
    request.setRawHeader(b"User-Agent", USER_AGENT.encode("utf-8"))

    answer = _answer(request, urlencode({"data": query}).encode("ascii"), feedback)
    if answer.failed:
        raise _transport_failure(answer)
    if not answer.status:
        # QGIS reports a reply it dropped at its own network timeout as a success without a status.
        raise Unanswered(_failure("no answer before the QGIS network timeout"))

    payload = answer.body
    _check_size(payload)
    text = payload.decode("utf-8", errors="replace")
    _check_shape(text)
    _check_remark(text)
    return text


def _answer(request: QNetworkRequest, payload: bytes, feedback: Any) -> Answer:
    if feedback is None:
        # The main thread's fallback: the streamed exchange is made for a worker thread.
        return send(request, payload)
    body = bytearray()

    def collect(chunk: bytes, _status: int) -> None:
        body.extend(chunk)
        _check_size(body)
        feedback.setProcessedCount(len(body))

    answer = send(request, payload, feedback, on_data=collect, idle_timeout_s=QUIET_SECONDS)
    return replace(answer, body=bytes(body))


def _transport_failure(answer: Any) -> ValueError:
    refused = CLIENT_ERROR <= answer.status < SERVER_ERROR and answer.status != BUSY_STATUS
    said = _refusal(answer.body) if refused else ""
    if said:
        return ValueError(REFUSED.format(said=said))
    if answer.timed_out:
        return Unanswered(_failure(NO_ANSWER.format(seconds=QUIET_SECONDS)))
    if refused or answer.cancelled:
        return ValueError(_failure(answer.error))
    return (Full if answer.status in FULL_STATUSES else Unanswered)(_failure(answer.error))


def _refusal(body: bytes) -> str:
    found = REFUSAL.findall(body.decode("utf-8", errors="replace"))
    return " ".join(" ".join(html.unescape(item).split()) for item in found)[:MAX_REMARK_CHARS]


def _busy(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in BUSY_MARKERS)


def _unanswered(text: str) -> type[Unanswered]:
    lowered = text.lower()
    return Full if any(marker in lowered for marker in FULL_MARKERS) else Unanswered


def _cancelled(feedback: Any) -> bool:
    return feedback is not None and bool(feedback.isCanceled())


def _host(url: str) -> str:
    return urlsplit(url).hostname or url


def _check_size(payload: bytes | bytearray) -> None:
    if len(payload) > MAX_BYTES:
        raise ValueError(TOO_BIG.format(limit=MAX_BYTES // 1024 // 1024))


def _check_shape(text: str) -> None:
    if all(marker in text for marker in EMPTY_MARKERS):
        return
    said = _refusal(text.encode("utf-8")) or f"{text.strip()[:200]}."
    if _busy(text):
        raise _unanswered(text)(SERVER_FAILED.format(said=said))
    raise ValueError(NOT_OSM.format(said=said))


def _check_remark(text: str) -> None:
    found = REMARK.search(text)
    if found is None:
        return
    remark = " ".join(html.unescape(found.group(1)).split())[:MAX_REMARK_CHARS]
    failure = _unanswered(remark) if _busy(remark) else ValueError
    raise failure(BROKEN_OFF.format(remark=remark))


def _failure(message: str) -> str:
    return (
        f"Could not fetch data from Overpass: {message or 'the service is unavailable'}. "
        "The service is public and often busy — retry later or narrow the query down."
    )
