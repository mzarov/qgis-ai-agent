import json
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtNetwork import QNetworkRequest, QSslSocket

from ai_agent.core.llm import extra_headers
from ai_agent.core.llm.dialects import (
    ANTHROPIC_PATH,
    OPENAI_PATH,
    RESPONSES_PATH,
    headers_for,
    host_of,
    is_loopback_host,
    path_for,
    resolve,
    safe_endpoint_label,
)
from ai_agent.core.settings import (
    credential_store_failure_message,
    get_api_key,
    get_api_url,
    get_auth_type,
    get_credential_store_error,
    get_dialect,
    get_extra_headers,
    get_model,
    get_verify_ssl,
)
from ai_agent.i18n import tr
from ai_agent.qgis_tools.common.network import Answer, network_timeout_s, send

DEFAULT_TIMEOUT = 120
# A local model on a CPU reads the first request, about 6000 tokens, for minutes before its first token.
LOCAL_TIMEOUT = 600
TIMEOUT_TOLERANCE = 0.95
BLOCKING_TIMEOUT_FACTOR = 5
RETRY_AFTER_HEADER = "retry-after"
MODEL_TIMED_OUT = tr(
    "{endpoint} did not answer within {seconds} s. The model may still be working on it; "
    "try again, or use a faster model."
)
QGIS_TIMED_OUT = tr(
    "{endpoint} did not answer within {seconds} s, the QGIS network timeout. "
    "Raise it in Settings → Options → Network → Timeout, or use a faster model."
)
MISSING_KEY_MSG = tr(
    "No API key. Set one in Settings — or connect to a local model: an address on localhost needs no key."
)
ERROR_BODY_LIMIT = 300
ERROR_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
    "invalid_prompt": 400,
    "rate_limit_exceeded": 429,
    "server_error": 500,
}
DEFAULT_ERROR_STATUS = 502
REQUEST_PATHS = (OPENAI_PATH, ANTHROPIC_PATH, RESPONSES_PATH)
# QNetworkReply::NetworkError by number: the statistics count the cause, the Qt text stays on the machine.
LINK_CAUSES = {1: "refused", 2: "closed", 3: "dns", 4: "timeout", 5: "aborted", 6: "ssl"}
PROXY_ERRORS = range(101, 200)
ANSWER_KEYS = ("choices", "content")
TRANSPORT_FAILED = tr(
    "Could not reach {endpoint}: {reason}. Check the address, the network and the QGIS proxy settings."
)
URL_SECRET_KEYS = {
    "api-key",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "awsaccesskeyid",
    "bearer",
    "client-secret",
    "client_secret",
    "credential",
    "credentials",
    "googleaccessid",
    "id-token",
    "id_token",
    "key",
    "password",
    "passwd",
    "pwd",
    "refresh-token",
    "refresh_token",
    "secret",
    "token",
    "access-token",
    "access_token",
    "sig",
    "signature",
    "x-amz-credential",
    "x-amz-security-token",
    "x-amz-signature",
    "x-goog-api-key",
    "x-goog-credential",
    "x-goog-signature",
}
URL_SECRET_SUFFIXES = (
    "-api-key",
    "-credential",
    "-password",
    "-secret",
    "-signature",
    "-token",
    "_api_key",
    "_credential",
    "_password",
    "_secret",
    "_signature",
    "_token",
)


MASKED_KEY = "[redacted]"
SECRET_PATTERNS = (
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{8,}"), MASKED_KEY),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1" + MASKED_KEY),
    (re.compile(r"(?i)(api[_-]?key[\"'\s:=]+)[A-Za-z0-9._\-]{8,}"), r"\1" + MASKED_KEY),
)


def scrub_secrets(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class ModelTimeout(ConnectionError):
    pass


class TransportFailure(ConnectionError):
    def __init__(self, message: str, cause: str = ""):
        super().__init__(message)
        self.cause = cause


def link_cause(code: int) -> str:
    if code in PROXY_ERRORS:
        return "proxy"
    return LINK_CAUSES.get(code, "network" if code else "")


class SetupError(ValueError):
    pass


class ApiResponseError(RuntimeError):
    def __init__(self, status_code: int, body: str, message: str | None = None, retry_after: float | None = None):
        shown = scrub_secrets(body[:ERROR_BODY_LIMIT])
        # A caller's own message may quote the body too: scrub whatever reaches the chat.
        super().__init__(scrub_secrets(message or tr("The API returned {0}: {1}").format(status_code, shown)))
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after


def error_status(error: dict[str, Any]) -> int:
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        return code
    for field in ("type", "code"):
        status = ERROR_STATUS.get(str(error.get(field) or ""))
        if status:
            return status
    return DEFAULT_ERROR_STATUS


def blocking_timeout(idle_timeout: int) -> int:
    return int(idle_timeout) * BLOCKING_TIMEOUT_FACTOR


def retry_after_of(answer: Answer) -> float | None:
    raw = answer.headers.get(RETRY_AFTER_HEADER, "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def resolve_endpoint(url_override: str | None = None) -> str:
    url = _without_request_path((url_override or get_api_url() or "").strip().rstrip("/"))
    if not url:
        raise SetupError(tr("No API URL. Set one in Settings."))
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise SetupError(tr("The API URL is malformed. Check its host, brackets and port.")) from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise SetupError(tr("The API URL must use http or https."))
    try:
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise SetupError(tr("The API URL is malformed. Check its host, brackets and port.")) from None
    if not host:
        raise SetupError(tr("The API URL is malformed. Check its host, brackets and port."))
    if scheme == "http" and not is_local(url):
        raise SetupError(
            tr("A non-local model endpoint must use HTTPS. Use an SSH tunnel to localhost for a trusted LAN server.")
        )
    query_keys = {key.strip().lower() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
    has_query_secret = any(key in URL_SECRET_KEYS or key.endswith(URL_SECRET_SUFFIXES) for key in query_keys)
    if parsed.username is not None or has_query_secret:
        raise SetupError(
            tr("Do not put credentials in the API URL. Store the provider secret in the API key field instead.")
        )
    return url


def _without_request_path(url: str) -> str:
    # A full endpoint pasted from a provider's docs: the dialect adds this path itself.
    pasted = next((path for path in REQUEST_PATHS if url.lower().endswith(path)), "")
    return url[: len(url) - len(pasted)].rstrip("/")


def build_request(
    url_override: str | None = None,
    key_override: str | None = None,
    auth_type_override: str | None = None,
    model_override: str | None = None,
    dialect_override: str | None = None,
    extra_headers_override: str | None = None,
    path: str = "",
) -> tuple[str, dict[str, str], str]:
    url = resolve_endpoint(url_override)
    chosen = dialect_override if dialect_override is not None else get_dialect()
    dialect = resolve(url, chosen)
    key = ((key_override if key_override is not None else get_api_key(url, dialect)) or "").strip()
    if not key and not is_local(url):
        if get_credential_store_error():
            raise RuntimeError(credential_store_failure_message())
        raise SetupError(MISSING_KEY_MSG)
    auth_type = auth_type_override if auth_type_override is not None else get_auth_type()
    extra = extra_headers_override if extra_headers_override is not None else get_extra_headers()
    # The user's headers come first: whatever the transport sets itself always wins.
    headers = {**extra_headers.lenient(extra), **headers_for(dialect, key, auth_type, url)}
    model = (model_override if model_override is not None else get_model()) or ""
    return _with_path(url, path or path_for(dialect)), headers, model


def _with_path(url: str, path: str) -> str:
    if "?" not in url:
        return url + path
    # A gateway's query (api-version=…) stays a query: the path goes before it.
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + path))


def is_local(url: str) -> bool:
    return is_loopback_host(host_of(url))


def idle_timeout(url: str) -> int:
    return LOCAL_TIMEOUT if is_local(url) else DEFAULT_TIMEOUT


def post_json(
    endpoint: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: int = DEFAULT_TIMEOUT,
    verify_override: bool | None = None,
    feedback: Any = None,
) -> dict[str, Any]:
    request = build_network_request(endpoint, headers, verify_override, timeout)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    started = time.monotonic()
    answer = send(request, payload, feedback)
    text = answer.body.decode("utf-8", errors="replace")
    if answer.status >= 400:
        raise ApiResponseError(answer.status, text, retry_after=retry_after_of(answer))
    # QGIS aborts a request at its own network timeout and still reports success, with no HTTP status.
    if answer.failed or not answer.status:
        cancelled = answer.cancelled or (feedback is not None and bool(feedback.isCanceled()))
        raise _transport_failure(answer, endpoint, time.monotonic() - started, timeout, cancelled)
    return _decoded(text, answer.status)


def _transport_failure(answer: Answer, endpoint: str, elapsed: float, timeout: int, cancelled: bool) -> ConnectionError:
    label = safe_endpoint_label(endpoint)
    qgis_limit = network_timeout_s()
    if not cancelled and 0 < qgis_limit < timeout and elapsed >= qgis_limit * TIMEOUT_TOLERANCE:
        return ModelTimeout(QGIS_TIMED_OUT.format(endpoint=label, seconds=int(qgis_limit)))
    if not cancelled and elapsed >= timeout * TIMEOUT_TOLERANCE:
        return ModelTimeout(MODEL_TIMED_OUT.format(endpoint=label, seconds=int(timeout)))
    reason = answer.error or tr("service unavailable")
    return TransportFailure(TRANSPORT_FAILED.format(endpoint=label, reason=reason), link_cause(answer.code))


def build_network_request(
    endpoint: str,
    headers: dict[str, str],
    verify_override: bool | None,
    timeout: int = DEFAULT_TIMEOUT,
) -> QNetworkRequest:
    request = QNetworkRequest(QUrl(endpoint))
    for name, value in headers.items():
        request.setRawHeader(name.encode("utf-8"), value.encode("utf-8"))
    request.setAttribute(
        QNetworkRequest.Attribute.RedirectPolicyAttribute,
        QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy,
    )
    request.setAttribute(
        QNetworkRequest.Attribute.CacheLoadControlAttribute,
        QNetworkRequest.CacheLoadControl.AlwaysNetwork,
    )
    request.setAttribute(QNetworkRequest.Attribute.CacheSaveControlAttribute, False)
    request.setAttribute(
        QNetworkRequest.Attribute.CookieLoadControlAttribute,
        QNetworkRequest.LoadControl.Manual,
    )
    request.setAttribute(
        QNetworkRequest.Attribute.CookieSaveControlAttribute,
        QNetworkRequest.LoadControl.Manual,
    )
    request.setAttribute(
        QNetworkRequest.Attribute.AuthenticationReuseAttribute,
        QNetworkRequest.LoadControl.Manual,
    )
    if timeout > 0:
        request.setTransferTimeout(int(timeout * 1000))
    verify_ssl = bool(verify_override) if verify_override is not None else True
    if not verify_ssl:
        configuration = request.sslConfiguration()
        configuration.setPeerVerifyMode(_verify_none_mode())
        request.setSslConfiguration(configuration)
    return request


def _verify_none_mode() -> Any:
    return QSslSocket.PeerVerifyMode.VerifyNone


def _decoded(text: str, status: int) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except ValueError:
        raise ApiResponseError(
            status, text, tr("The API returned non-JSON: {0}").format(text[:ERROR_BODY_LIMIT])
        ) from None
    if not isinstance(parsed, dict):
        raise ApiResponseError(status, text, tr("The API returned something that is not a JSON object."))
    # OpenRouter reports a failure after it accepted the request as an error object under status 200.
    error = parsed.get("error")
    if error and not any(key in parsed for key in ANSWER_KEYS):
        detail = error if isinstance(error, dict) else {"message": str(error)}
        raise ApiResponseError(error_status(detail), json.dumps(detail, ensure_ascii=False))
    return parsed


def post_chat_completion(
    messages: list[dict[str, Any]],
    extra_body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    **overrides: Any,
) -> dict[str, Any]:
    base_url = resolve_endpoint(overrides.get("url_override"))
    verify_override = overrides.get("verify_override")
    if verify_override is None:
        verify_override = get_verify_ssl(base_url)
    endpoint, headers, model = build_request(
        overrides.get("url_override"),
        overrides.get("key_override"),
        overrides.get("auth_type_override"),
        overrides.get("model_override"),
        overrides.get("dialect_override"),
        overrides.get("extra_headers_override"),
    )
    body = {"model": model, "messages": messages, "stream": False}
    if extra_body:
        body.update(extra_body)
    return post_json(
        endpoint,
        headers,
        body,
        timeout,
        verify_override,
        overrides.get("feedback_override"),
    )
