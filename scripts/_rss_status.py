"""RSS収集結果のステータス契約、障害フィンガープリント、通知重複抑止、原子的状態保存。"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import tempfile
import urllib.error
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from scripts._safe_logging import redact_credentials, redact_data
    from scripts._url import normalize_url
except ImportError:
    from _safe_logging import redact_credentials, redact_data
    from _url import normalize_url

STATUS_SCHEMA_VERSION = 1
FAILURE_STATE_SCHEMA_VERSION = 1

FEED_STATUS_SUCCEEDED = "succeeded"
FEED_STATUS_EMPTY = "empty"
FEED_STATUS_FAILED = "failed"

COLLECTION_ALL_SUCCEEDED = "all_succeeded"
COLLECTION_PARTIAL_FAILURE = "partial_failure"
COLLECTION_ALL_FAILED = "all_failed"
COLLECTION_ALL_EMPTY = "all_empty"
COLLECTION_FAILED = "failed"

REASON_FETCH_EXCEPTION = "fetch_exception"
REASON_HTTP_ERROR = "http_error"
REASON_INVALID_FEED = "invalid_feed"
REASON_CONFIG_ERROR = "config_error"
REASON_UNEXPECTED_ERROR = "unexpected_error"

DEFAULT_FAILURE_COOLDOWN_HOURS = 24
DEFAULT_FEED_RETRIES = 0
MAX_FEED_RETRIES = 3
TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


def format_utc_iso(dt: datetime) -> str:
    """UTC の ISO-8601 文字列（秒精度・Z終端）へ整形する。"""
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc_iso(value: str) -> datetime | None:
    """ISO-8601 文字列を UTC の datetime へ変換する。不正値は None。"""
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def safe_http_status(value: object) -> int | None:
    """標準 int の 100..599 のみを有効な HTTP ステータスとして返す。"""
    if type(value) is int and 100 <= value <= 599:
        return value
    return None


def classify_parsed_feed(parsed: object) -> tuple[str, str | None, int | None, str | None, str]:
    """feedparser の解析結果を succeeded / empty / failed に分類する。

    Returns:
        (status, reason, http_status, error_type, diagnostic)
    """
    http_status = safe_http_status(getattr(parsed, "status", None))
    if http_status is not None and http_status >= 400:
        return (
            FEED_STATUS_FAILED,
            REASON_HTTP_ERROR,
            http_status,
            None,
            f"{REASON_HTTP_ERROR}: HTTP {http_status}",
        )

    version = getattr(parsed, "version", None)
    raw_entries = getattr(parsed, "entries", None)
    entries = raw_entries if isinstance(raw_entries, list) else []
    bozo = bool(getattr(parsed, "bozo", False))
    bozo_exc = getattr(parsed, "bozo_exception", None)

    unrecognized_empty = not entries and isinstance(parsed, dict) and not version
    if version == "" or (bozo and not entries) or unrecognized_empty:
        if isinstance(bozo_exc, urllib.error.HTTPError):
            err_code = safe_http_status(getattr(bozo_exc, "code", None))
            err_type = type(bozo_exc).__name__
            if err_code is not None:
                return (
                    FEED_STATUS_FAILED,
                    REASON_HTTP_ERROR,
                    err_code,
                    err_type,
                    f"{REASON_HTTP_ERROR}: HTTP {err_code}",
                )
            return (
                FEED_STATUS_FAILED,
                REASON_HTTP_ERROR,
                http_status,
                err_type,
                f"{REASON_HTTP_ERROR}: {err_type}",
            )
        if isinstance(bozo_exc, (urllib.error.URLError, OSError, http.client.HTTPException)):
            err_type = type(bozo_exc).__name__
            return (
                FEED_STATUS_FAILED,
                REASON_FETCH_EXCEPTION,
                http_status,
                err_type,
                f"{REASON_FETCH_EXCEPTION}: {err_type}",
            )
        err_type = type(bozo_exc).__name__ if isinstance(bozo_exc, BaseException) else None
        diagnostic = f"{REASON_INVALID_FEED}: {err_type}" if err_type else REASON_INVALID_FEED
        return (FEED_STATUS_FAILED, REASON_INVALID_FEED, http_status, err_type, diagnostic)

    if not entries:
        return (FEED_STATUS_EMPTY, None, http_status, None, "valid_empty_feed")

    diagnostic = "ok_with_parse_warning" if bozo else "ok"
    return (FEED_STATUS_SUCCEEDED, None, http_status, None, diagnostic)


def is_retryable_failure(reason: str | None, http_status: int | None) -> bool:
    """同一実行内で再試行可能な一時障害かを判定する。"""
    if reason == REASON_FETCH_EXCEPTION:
        return True
    if reason == REASON_HTTP_ERROR and http_status in TRANSIENT_HTTP_STATUSES:
        return True
    return False


def summarize_feed_results(feed_results: list[dict[str, Any]]) -> dict[str, int]:
    """フィード別の状態件数を集計する。"""
    succeeded = sum(1 for item in feed_results if item.get("status") == FEED_STATUS_SUCCEEDED)
    empty = sum(1 for item in feed_results if item.get("status") == FEED_STATUS_EMPTY)
    failed = sum(1 for item in feed_results if item.get("status") == FEED_STATUS_FAILED)
    return {
        "total": len(feed_results),
        "succeeded": succeeded,
        "empty": empty,
        "failed": failed,
    }


def determine_collection_status(
    feed_results: list[dict[str, Any]],
    *,
    fallback_article_count: int = 0,
) -> str:
    """フィード別結果から全体の収集ステータスを判定する。"""
    if not feed_results:
        return COLLECTION_ALL_SUCCEEDED if fallback_article_count > 0 else COLLECTION_ALL_EMPTY

    summary = summarize_feed_results(feed_results)
    if summary["failed"] == summary["total"]:
        return COLLECTION_ALL_FAILED
    if summary["failed"] > 0:
        return COLLECTION_PARTIAL_FAILURE
    if summary["succeeded"] == 0:
        return COLLECTION_ALL_EMPTY
    return COLLECTION_ALL_SUCCEEDED


def _safe_normalize_url(url: str) -> str:
    """サニタイズ済みURLを安全に正規化する。不正URLでも例外で落とさない。"""
    sanitized = redact_credentials(url)
    try:
        return normalize_url(sanitized)
    except ValueError:
        return sanitized


def compute_failure_fingerprint(
    collection: str,
    feed_results: list[dict[str, Any]],
    *,
    error_detail: str = "",
) -> str | None:
    """同一障害を識別するための決定的な SHA-256 フィンガープリントを生成する。"""
    if collection not in (COLLECTION_ALL_FAILED, COLLECTION_PARTIAL_FAILURE, COLLECTION_FAILED):
        return None

    failed_items = sorted(
        [
            {
                "name": str(item.get("name") or ""),
                "url": _safe_normalize_url(str(item.get("url") or "")) if item.get("url") else "",
                "reason": str(item.get("reason") or ""),
                "http_status": safe_http_status(item.get("http_status")),
                "error_type": str(item.get("error_type") or ""),
            }
            for item in feed_results
            if item.get("status") == FEED_STATUS_FAILED
        ],
        key=lambda row: (row["name"], row["url"], row["reason"], row["http_status"] or 0, row["error_type"]),
    )
    payload = {
        "collection": collection,
        "failed_feeds": failed_items,
        "error_detail": redact_credentials(error_detail) if error_detail else "",
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def empty_failure_state() -> dict[str, Any]:
    """初期状態の障害通知ステートを返す。"""
    return {
        "schema_version": FAILURE_STATE_SCHEMA_VERSION,
        "active_failure": None,
        "last_recovered_at": None,
    }


def _is_non_negative_int(value: object) -> bool:
    """bool を除外し、0 以上の標準 int であるか判定する。"""
    return type(value) is int and value >= 0


def _is_valid_iso_timestamp(value: object) -> bool:
    """ISO-8601 日時文字列として解釈可能かを判定する。"""
    return isinstance(value, str) and parse_utc_iso(value) is not None


def load_failure_state(path: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    """障害通知ステートを読み込む。シンボリックリンクや破損時は None とエラー種別を返す。"""
    if path is None:
        return empty_failure_state(), None
    if path.is_symlink():
        return None, "invalid_failure_state"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return empty_failure_state(), None
    except OSError:
        return None, "invalid_failure_state"

    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None, "invalid_failure_state"

    if not isinstance(raw, dict):
        return None, "invalid_failure_state"

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != FAILURE_STATE_SCHEMA_VERSION:
        return None, "invalid_failure_state"

    last_recovered_at = raw.get("last_recovered_at")
    if last_recovered_at is not None and not _is_valid_iso_timestamp(last_recovered_at):
        return None, "invalid_failure_state"

    active = raw.get("active_failure")
    if active is not None:
        if not isinstance(active, dict):
            return None, "invalid_failure_state"
        fingerprint = active.get("fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            return None, "invalid_failure_state"
        if not _is_non_negative_int(active.get("consecutive_occurrences")):
            return None, "invalid_failure_state"
        if not _is_non_negative_int(active.get("notification_count")):
            return None, "invalid_failure_state"
        last_notified_at = active.get("last_notified_at")
        if last_notified_at is not None and not _is_valid_iso_timestamp(last_notified_at):
            return None, "invalid_failure_state"
        if not _is_valid_iso_timestamp(active.get("first_seen_at")):
            return None, "invalid_failure_state"
        if not _is_valid_iso_timestamp(active.get("last_seen_at")):
            return None, "invalid_failure_state"
        failed_feeds = active.get("failed_feeds")
        if failed_feeds is not None and (
            not isinstance(failed_feeds, list) or not all(isinstance(name, str) for name in failed_feeds)
        ):
            return None, "invalid_failure_state"

    return {
        "schema_version": FAILURE_STATE_SCHEMA_VERSION,
        "active_failure": active,
        "last_recovered_at": last_recovered_at,
    }, None


def evaluate_failure_notification(
    collection: str,
    feed_results: list[dict[str, Any]],
    *,
    state: dict[str, Any] | None,
    state_error: str | None,
    now: datetime,
    cooldown_hours: int = DEFAULT_FAILURE_COOLDOWN_HOURS,
    max_notifications: int | None = None,
    error_detail: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """障害通知の要否・抑止理由・次期ステート候補を算出する。"""
    now_iso = format_utc_iso(now)

    if collection in (COLLECTION_ALL_SUCCEEDED, COLLECTION_ALL_EMPTY):
        plan = {
            "required": False,
            "should_notify": False,
            "decision": "no_failure",
            "status": "not_needed",
            "fingerprint": None,
            "consecutive_occurrences": 0,
            "notification_count": 0,
            "cooldown_hours": cooldown_hours,
            "next_eligible_at": None,
        }
        if state is not None and state.get("active_failure") is not None:
            recovered_state = {
                "schema_version": FAILURE_STATE_SCHEMA_VERSION,
                "active_failure": None,
                "last_recovered_at": now_iso,
            }
            return plan, recovered_state
        return plan, None

    fingerprint = compute_failure_fingerprint(collection, feed_results, error_detail=error_detail)
    if state_error is not None or state is None:
        return (
            {
                "required": True,
                "should_notify": False,
                "decision": "suppressed_corrupt_state",
                "status": "suppressed",
                "fingerprint": fingerprint,
                "consecutive_occurrences": 0,
                "notification_count": 0,
                "cooldown_hours": cooldown_hours,
                "next_eligible_at": None,
            },
            None,
        )

    active = state.get("active_failure")
    same_failure = isinstance(active, dict) and active.get("fingerprint") == fingerprint
    failed_feed_names = [
        str(item.get("name") or "") for item in feed_results if item.get("status") == FEED_STATUS_FAILED
    ]

    if not same_failure:
        first_seen_at = now_iso
        consecutive_occurrences = 1
        notification_count = 0
        last_notified_at: str | None = None
        should_notify = max_notifications is None or max_notifications > 0
        decision = "notify_new" if should_notify else "suppressed_max_notifications"
        next_eligible_at = now_iso if should_notify else None
    else:
        first_seen_at = str(active.get("first_seen_at") or now_iso)
        consecutive_occurrences = int(active.get("consecutive_occurrences") or 0) + 1
        notification_count = int(active.get("notification_count") or 0)
        raw_last_notified = active.get("last_notified_at")
        last_notified_at = raw_last_notified if isinstance(raw_last_notified, str) else None
        last_notified_dt = parse_utc_iso(last_notified_at) if last_notified_at else None

        if max_notifications is not None and notification_count >= max_notifications:
            should_notify = False
            decision = "suppressed_max_notifications"
            next_eligible_at = None
        elif last_notified_dt is None:
            should_notify = True
            decision = "notify_retry"
            next_eligible_at = now_iso
        elif cooldown_hours <= 0:
            should_notify = True
            decision = "notify_cooldown_elapsed"
            next_eligible_at = now_iso
        else:
            eligible_dt = last_notified_dt + timedelta(hours=cooldown_hours)
            if now < eligible_dt:
                should_notify = False
                decision = "suppressed_cooldown"
                next_eligible_at = format_utc_iso(eligible_dt)
            else:
                should_notify = True
                decision = "notify_cooldown_elapsed"
                next_eligible_at = now_iso

    plan = {
        "required": True,
        "should_notify": should_notify,
        "decision": decision,
        "status": "pending" if should_notify else "suppressed",
        "fingerprint": fingerprint,
        "consecutive_occurrences": consecutive_occurrences,
        "notification_count": notification_count,
        "cooldown_hours": cooldown_hours,
        "next_eligible_at": next_eligible_at,
    }
    next_state = {
        "schema_version": FAILURE_STATE_SCHEMA_VERSION,
        "active_failure": {
            "fingerprint": fingerprint,
            "collection": collection,
            "first_seen_at": first_seen_at,
            "last_seen_at": now_iso,
            "last_notified_at": last_notified_at,
            "consecutive_occurrences": consecutive_occurrences,
            "notification_count": notification_count,
            "failed_feeds": failed_feed_names,
        },
        "last_recovered_at": state.get("last_recovered_at"),
    }
    return plan, next_state


def apply_notification_outcome(
    plan: dict[str, Any],
    next_state: dict[str, Any] | None,
    *,
    status: str,
    notified: bool,
    now: datetime,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """通知送信結果に応じて plan と保存用ステートを確定する。"""
    updated_plan = dict(plan)
    updated_plan["status"] = status
    updated_state = json.loads(json.dumps(next_state)) if next_state is not None else None

    if notified:
        now_iso = format_utc_iso(now)
        new_count = int(updated_plan.get("notification_count") or 0) + 1
        cooldown_hours = int(updated_plan.get("cooldown_hours") or 0)
        updated_plan["notification_count"] = new_count
        updated_plan["next_eligible_at"] = format_utc_iso(now + timedelta(hours=cooldown_hours))
        if updated_state is not None and isinstance(updated_state.get("active_failure"), dict):
            updated_state["active_failure"]["last_notified_at"] = now_iso
            updated_state["active_failure"]["notification_count"] = new_count

    return updated_plan, updated_state


def atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    webhook_url: str = "",
    extra_secrets: Iterable[str] = (),
) -> None:
    """JSON ファイルをサニタイズし、シンボリックリンクを拒否しつつ 0o600 で原子的に書き込む。"""
    if path.is_symlink():
        raise OSError("refusing to write symlink target")
    safe_payload = redact_data(payload, webhook_url, extra_secrets=extra_secrets)
    serialized = json.dumps(safe_payload, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, 0o600)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise OSError("refusing to write symlink target")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def build_discord_failure_payload(
    *,
    collection: str,
    feed_summary: dict[str, int],
    feed_results: list[dict[str, Any]],
    failure_notification: dict[str, Any],
    webhook_url: str = "",
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """サニタイズ済みの RSS 障害アラート用 Discord ペイロードを構築する。"""
    is_all_failed = collection == COLLECTION_ALL_FAILED
    title = "RSS全フィードの取得に失敗しました" if is_all_failed else "RSS一部フィードの取得に失敗しました"
    color = 15158332 if is_all_failed else 15105570  # 赤 / オレンジ

    failed_lines = [
        f"- {item['name']}: {item.get('diagnostic') or item.get('reason') or 'failed'}"
        for item in feed_results
        if item.get("status") == FEED_STATUS_FAILED
    ]
    detail_text = "\n".join(failed_lines[:10]) if failed_lines else "障害詳細なし"
    if len(failed_lines) > 10:
        detail_text += f"\n...他 {len(failed_lines) - 10}件"

    fingerprint = str(failure_notification.get("fingerprint") or "")
    fingerprint_short = fingerprint[:12] if fingerprint else "none"
    occurrences = int(failure_notification.get("consecutive_occurrences") or 1)
    cooldown_hours = int(failure_notification.get("cooldown_hours") or DEFAULT_FAILURE_COOLDOWN_HOURS)

    payload = {
        "content": title,
        "embeds": [
            {
                "title": title,
                "description": detail_text,
                "color": color,
                "fields": [
                    {"name": "収集状態", "value": collection, "inline": True},
                    {
                        "name": "フィード内訳",
                        "value": (
                            f"成功: {feed_summary.get('succeeded', 0)} / "
                            f"空: {feed_summary.get('empty', 0)} / "
                            f"失敗: {feed_summary.get('failed', 0)} "
                            f"(計 {feed_summary.get('total', 0)})"
                        ),
                        "inline": True,
                    },
                    {
                        "name": "障害識別",
                        "value": f"`{fingerprint_short}` (連続 {occurrences}回 / 抑止 {cooldown_hours}h)",
                        "inline": False,
                    },
                ],
                "footer": {"text": "QA Knowledge RSS障害監視"},
            }
        ],
    }
    return redact_data(payload, webhook_url, extra_secrets=extra_secrets)
