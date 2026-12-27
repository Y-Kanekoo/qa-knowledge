"""Diagnostics, reports, and state files must never leak credentials."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, urlsplit

# URL はホストを確認し、HTTP デバッグログ中のパス単独表記は
# Discord の ID・トークン形式に限って伏せ字にする。
_FULL_DISCORD_WEBHOOK = re.compile(
    r"https?://(?:[\w-]+\.)*discord(?:app)?\.com(?::\d+)?"
    r"/api(?:/v\d+)?/webhooks/[^\s<>\"'`]+",
    re.IGNORECASE,
)
_WEBHOOK = re.compile(
    r"(?P<url>https?://[^\s<>\"'`]*?)?"
    r"(?P<path>/api(?:/v\d+)?/webhooks/[^\s<>\"'`]+)",
    re.IGNORECASE,
)
_PATH_ONLY_WEBHOOK = re.compile(r"/api(?:/v\d+)?/webhooks/\d{6,}/[A-Za-z0-9_-]{20,}", re.IGNORECASE)
_ENCODED_DISCORD_WEBHOOK = re.compile(
    r"https?%3A%2F%2F(?:[\w-]+(?:\.|%2E))*discord(?:app)?(?:\.|%2E)com"
    r"(?:%3A\d+)?%2Fapi(?:%2Fv\d+)?%2Fwebhooks%2F[^\s<>\"'`]+",
    re.IGNORECASE,
)
_SLACK_WEBHOOK = re.compile(
    r"https?://hooks\.slack\.com(?::\d+)?/services/[^\s<>\"'`]+",
    re.IGNORECASE,
)
_ENCODED_SLACK_WEBHOOK = re.compile(
    r"https?%3A%2F%2Fhooks(?:\.|%2E)slack(?:\.|%2E)com"
    r"(?:%3A\d+)?%2Fservices%2F[^\s<>\"'`]+",
    re.IGNORECASE,
)
_AUTH_HEADER = re.compile(
    r"(?i)(?P<prefix>[\"']?\b(?:authorization|proxy-authorization)\b[\"']?\s*[:=]\s*)"
    r"(?P<quote>[\"']?)(?:bearer|basic|token|digest|apikey)\s+[^\s\"',;}\])]+(?P=quote)",
)
_API_KEY_HEADER = re.compile(
    r"(?i)(?P<prefix>[\"']?\b(?:x-api-key|api-key|x-auth-token)\b[\"']?\s*[:=]\s*)"
    r"(?P<quote>[\"']?)[^\s\"',;}\])]+(?P=quote)",
)
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")
_KNOWN_TOKENS = re.compile(
    r"\b(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r")\b",
)
_URL_USERINFO = re.compile(r"(?P<scheme>https?://)[^/\s@<>\"'`]+@", re.IGNORECASE)
_SENSITIVE_QUERY_PARAM = re.compile(
    r"(?i)(?P<prefix>[?&](?:token|access_token|api_key|apikey|key|secret|auth|password|passwd|sig|signature)=)"
    r"[^&\s<>\"'`]+",
)


def _redact_webhook_match(match: re.Match[str]) -> str:
    url = match.group("url")
    if url:
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return "[REDACTED_WEBHOOK]"
        if not any(host == domain or host.endswith("." + domain) for domain in ("discord.com", "discordapp.com")):
            return match.group(0)
    elif not _PATH_ONLY_WEBHOOK.match(match.group("path")):
        return match.group(0)
    return "[REDACTED_WEBHOOK]"


def _collect_secret_variants(webhook_url: str, extra_secrets: Iterable[str]) -> set[str]:
    secrets = {s for s in extra_secrets if s}
    if webhook_url:
        secrets.add(webhook_url)
        try:
            path = urlsplit(webhook_url).path
            if "/webhooks/" in path:
                secrets.add(path)
                token = path.split("/webhooks/", 1)[1].split("/")
                if len(token) > 1 and token[1]:
                    secrets.add(token[1])
            elif "/services/" in path:
                secrets.add(path)
                tail = path.split("/services/", 1)[1].strip("/")
                if tail:
                    secrets.add(tail)
        except ValueError:
            pass
    variants: set[str] = set()
    for secret in secrets:
        variants.update((secret, quote(secret, safe=""), secret.replace("/", r"\/")))
    return variants


def redact_credentials(
    text: str,
    webhook_url: str = "",
    *,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Remove webhook URLs, tokens, auth headers, and URL credentials."""
    for secret in sorted(_collect_secret_variants(webhook_url, extra_secrets), key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    text = _FULL_DISCORD_WEBHOOK.sub("[REDACTED_WEBHOOK]", text)
    text = _ENCODED_DISCORD_WEBHOOK.sub("[REDACTED_WEBHOOK]", text)
    text = _SLACK_WEBHOOK.sub("[REDACTED_WEBHOOK]", text)
    text = _ENCODED_SLACK_WEBHOOK.sub("[REDACTED_WEBHOOK]", text)
    text = _WEBHOOK.sub(_redact_webhook_match, text)
    text = _AUTH_HEADER.sub(r"\g<prefix>\g<quote>[REDACTED_AUTH]\g<quote>", text)
    text = _API_KEY_HEADER.sub(r"\g<prefix>\g<quote>[REDACTED_TOKEN]\g<quote>", text)
    text = _BEARER_TOKEN.sub("Bearer [REDACTED_TOKEN]", text)
    text = _KNOWN_TOKENS.sub("[REDACTED_TOKEN]", text)
    text = _URL_USERINFO.sub(r"\g<scheme>REDACTED@", text)
    text = _SENSITIVE_QUERY_PARAM.sub(r"\g<prefix>[REDACTED]", text)
    return text


def redact_data(
    value: Any,
    webhook_url: str = "",
    *,
    extra_secrets: Iterable[str] = (),
) -> Any:
    """Recursively sanitize nested JSON-compatible structures."""
    if isinstance(value, str):
        return redact_credentials(value, webhook_url, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {
            (redact_credentials(k, webhook_url, extra_secrets=extra_secrets) if isinstance(k, str) else k): redact_data(
                v, webhook_url, extra_secrets=extra_secrets
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_data(item, webhook_url, extra_secrets=extra_secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_data(item, webhook_url, extra_secrets=extra_secrets) for item in value)
    return value


class CredentialRedactingFormatter(logging.Formatter):
    """Sanitize the final formatted message, including exception tracebacks."""

    def __init__(self, webhook_url: str = "", *, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__("[%(levelname)s] %(message)s")
        self.webhook_url = webhook_url
        self.extra_secrets = tuple(extra_secrets)

    def format(self, record: logging.LogRecord) -> str:
        return redact_credentials(
            super().format(record),
            self.webhook_url,
            extra_secrets=self.extra_secrets,
        )


class CredentialRedactingStreamHandler(logging.StreamHandler):
    """ログ整形に失敗しても、元のログ引数を stderr に出さない。"""

    def handleError(self, record: logging.LogRecord) -> None:
        # 標準実装は record の未加工の引数を stderr に書き出す。
        try:
            self.stream.write("[ERROR] ログ出力に失敗しました\n")
            self.flush()
        except Exception:
            pass
