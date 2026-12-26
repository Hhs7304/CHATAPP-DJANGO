"""Server-side adapter for NVIDIA and OpenAI-compatible text replies."""
import json
import logging
import socket
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings

FALLBACK_REPLY = "I'm unable to answer right now. Please try again shortly."
logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """A provider failure safe to show in the chat UI."""


class ProviderRequestError(ProviderError):
    """A failed request for which trying the next configured key may help."""


class NoRedirects(HTTPRedirectHandler):
    """Keep bearer credentials on the configured endpoint."""

    # urllib defines this signature.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def generate_reply(messages):
    """Return the next assistant message for the given conversation."""
    if settings.LLM_PROVIDER not in {"nvidia", "openai", "openai-compatible"}:
        logger.warning("AI reply unavailable: unsupported LLM_PROVIDER setting.")
        return FALLBACK_REPLY
    keys = []
    if settings.LLM_PROVIDER == "nvidia":
        keys.extend(settings.NVIDIA_API_KEYS)
    if settings.LLM_API_KEY:
        keys.append(settings.LLM_API_KEY)
    keys = list(dict.fromkeys(keys))[:5] or [""]
    for index, key in enumerate(keys, start=1):
        try:
            return _request_completion(messages, key, multiple_keys=len(keys) > 1)
        except ProviderRequestError as exc:
            logger.warning("AI request %s of %s failed: %s", index, len(keys), exc)
        except ProviderError as exc:
            logger.warning("AI reply unavailable: %s", exc)
            break
    return FALLBACK_REPLY


def _read_stream(response):
    """Collect assistant text from chat-completion server-sent events."""
    parts = []
    total = 0
    for line in response:
        total += len(line)
        if total > 1_000_000:
            raise ProviderRequestError("The provider's reply was too large.")
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        try:
            event = json.loads(data)
            for choice in event.get("choices", []):
                content = (choice.get("delta") or {}).get("content")
                if isinstance(content, str):
                    parts.append(content)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ProviderRequestError("The provider returned an unreadable stream.") from exc
    return "".join(parts).strip()


def _request_completion(messages, key, multiple_keys=False):
    """Send authenticated JSON and extract the first text reply."""
    endpoint = settings.LLM_API_BASE.rstrip("/") + "/chat/completions"
    try:
        url = urlsplit(endpoint)
        valid_endpoint = (
            url.hostname
            and not (url.username or url.password or url.query or url.fragment)
            and (
                url.scheme == "https"
                or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
            )
        )
    except ValueError as exc:
        raise ProviderError("Set LLM_API_BASE to a valid API base URL.") from exc
    if not valid_endpoint or not settings.LLM_MODEL:
        raise ProviderError("Set LLM_API_BASE and LLM_MODEL to valid provider settings.")

    if not key and (settings.LLM_PROVIDER == "openai" or url.scheme == "https"):
        raise ProviderError(
            "No API key loaded. Set NVIDIA_API_KEY (or LLM_API_KEY) in the same "
            "terminal used to start Django, then restart Django."
        )
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    system_prompt = {
        "role": "system",
        "content": "Reply in plain text only. Do not use markdown formatting, asterisks, or hyphen bullet points.",
    }
    payload = {
        "model": settings.LLM_MODEL,
        "messages": [system_prompt, *messages],
        "stream": False,
    }
    use_stream = settings.LLM_PROVIDER == "nvidia" and settings.LLM_MODEL == "nvidia/nemotron-3.5-bolt-e4b"
    if use_stream:
        payload["stream"] = True
        payload["max_tokens"] = 1024
        payload["chat_template_kwargs"] = {"enable_thinking": False}
        headers["Accept"] = "text/event-stream"

    timeout = settings.LLM_TIMEOUT_SECONDS
    if multiple_keys:
        timeout = min(timeout, settings.LLM_FAILOVER_TIMEOUT_SECONDS)
    request_stage = "waiting for response headers"
    try:
        request = Request(endpoint, json.dumps(payload).encode(), headers, method="POST")
        with build_opener(NoRedirects()).open(
            request, timeout=timeout
        ) as response:
            request_stage = "reading response body"
            if use_stream:
                content = _read_stream(response)
                if not content:
                    raise ProviderRequestError("The AI provider returned an empty text reply.")
                return content
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                raise ProviderRequestError("The provider's reply was too large.")
    except HTTPError as exc:
        exc.close()
        if exc.code in {401, 403}:
            raise ProviderRequestError("The provider rejected the API credentials.") from exc
        if exc.code == 429:
            raise ProviderRequestError("The provider rate limit or quota was reached.") from exc
        if exc.code >= 500 or exc.code == 408:
            raise ProviderRequestError(f"The provider returned HTTP {exc.code}.") from exc
        raise ProviderError(f"The provider returned HTTP {exc.code}. Try again.") from exc
    except (URLError, OSError, HTTPException, ValueError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            detail = f"request timed out while {request_stage}"
        elif isinstance(reason, socket.gaierror):
            detail = "provider hostname could not be resolved"
        else:
            detail = f"connection failed ({type(reason).__name__})"
        raise ProviderRequestError(
            f"Could not reach the AI provider: {detail}."
        ) from exc

    try:
        content = json.loads(body)["choices"][0]["message"]["content"]
        if isinstance(content, str) and content.strip():
            return content.strip()
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ProviderRequestError("The AI provider returned an unreadable reply.") from exc
    raise ProviderRequestError("The AI provider returned an empty text reply.")
