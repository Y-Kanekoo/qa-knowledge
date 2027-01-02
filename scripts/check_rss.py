#!/usr/bin/env python3
"""RSSフィードを巡回し、未収録のQA関連記事を検出するスクリプト。

feeds.yml に定義されたフィードを取得し、entries/ の既存URLと照合して
新着記事をリストアップする。フィード別・全体の収集状態と障害通知の重複抑止を扱う。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import feedparser
import frontmatter
import requests
import yaml

try:
    from scripts._http import build_safe_feed_handlers
    from scripts._markdown import escape_issue_markdown_cell, safe_markdown_url, sanitize_plain_title
    from scripts._rss_status import (
        COLLECTION_ALL_EMPTY,
        COLLECTION_ALL_FAILED,
        COLLECTION_ALL_SUCCEEDED,
        COLLECTION_FAILED,
        COLLECTION_PARTIAL_FAILURE,
        DEFAULT_FAILURE_COOLDOWN_HOURS,
        DEFAULT_FEED_RETRIES,
        FEED_STATUS_EMPTY,
        FEED_STATUS_FAILED,
        FEED_STATUS_SUCCEEDED,
        MAX_FEED_RETRIES,
        REASON_CONFIG_ERROR,
        REASON_FETCH_EXCEPTION,
        REASON_HTTP_ERROR,
        REASON_UNEXPECTED_ERROR,
        STATUS_SCHEMA_VERSION,
        apply_notification_outcome,
        atomic_write_json,
        build_discord_failure_payload,
        classify_parsed_feed,
        compute_failure_fingerprint,
        determine_collection_status,
        evaluate_failure_notification,
        format_utc_iso,
        is_retryable_failure,
        load_failure_state,
        safe_http_status,
        summarize_feed_results,
    )
    from scripts._safe_logging import (
        CredentialRedactingFormatter,
        CredentialRedactingStreamHandler,
        redact_credentials,
        redact_data,
    )
    from scripts._url import is_safe_http_url, normalize_url
except ImportError:
    from _http import build_safe_feed_handlers
    from _markdown import escape_issue_markdown_cell, safe_markdown_url, sanitize_plain_title
    from _rss_status import (
        COLLECTION_ALL_EMPTY,
        COLLECTION_ALL_FAILED,
        COLLECTION_ALL_SUCCEEDED,
        COLLECTION_FAILED,
        COLLECTION_PARTIAL_FAILURE,
        DEFAULT_FAILURE_COOLDOWN_HOURS,
        DEFAULT_FEED_RETRIES,
        FEED_STATUS_EMPTY,
        FEED_STATUS_FAILED,
        FEED_STATUS_SUCCEEDED,
        MAX_FEED_RETRIES,
        REASON_CONFIG_ERROR,
        REASON_FETCH_EXCEPTION,
        REASON_HTTP_ERROR,
        REASON_UNEXPECTED_ERROR,
        STATUS_SCHEMA_VERSION,
        apply_notification_outcome,
        atomic_write_json,
        build_discord_failure_payload,
        classify_parsed_feed,
        compute_failure_fingerprint,
        determine_collection_status,
        evaluate_failure_notification,
        format_utc_iso,
        is_retryable_failure,
        load_failure_state,
        safe_http_status,
        summarize_feed_results,
    )
    from _safe_logging import (
        CredentialRedactingFormatter,
        CredentialRedactingStreamHandler,
        redact_credentials,
        redact_data,
    )
    from _url import is_safe_http_url, normalize_url

# モジュールレベルのロガー
logger = logging.getLogger(__name__)

# プロジェクトルート
PROJECT_ROOT = Path(__file__).resolve().parent.parent
FEEDS_FILE = PROJECT_ROOT / "feeds.yml"
ENTRIES_DIR = PROJECT_ROOT / "entries"
DRAFTS_DIR = PROJECT_ROOT / "drafts"

_SENSITIVE_ENV_VARS = ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "GITHUB_TOKEN", "GH_TOKEN")

UNKNOWN_TITLE = "（タイトル不明）"

# Discord Embed の上限（超えると通知全体が HTTP 400 で拒否される）
DISCORD_TITLE_LIMIT = 256
DISCORD_FIELD_LIMIT = 1024

__all__ = [
    "COLLECTION_ALL_EMPTY",
    "COLLECTION_ALL_FAILED",
    "COLLECTION_ALL_SUCCEEDED",
    "COLLECTION_FAILED",
    "COLLECTION_PARTIAL_FAILURE",
    "DEFAULT_FAILURE_COOLDOWN_HOURS",
    "DEFAULT_FEED_RETRIES",
    "FEED_STATUS_EMPTY",
    "FEED_STATUS_FAILED",
    "FEED_STATUS_SUCCEEDED",
    "MAX_FEED_RETRIES",
    "check_feeds",
    "classify_parsed_feed",
    "compute_failure_fingerprint",
    "determine_collection_status",
    "evaluate_failure_notification",
    "format_markdown",
    "format_text",
    "load_existing_urls",
    "load_feeds_config",
    "main",
    "matches_keywords",
    "parse_published_date",
    "send_discord_failure_notification",
    "send_discord_notification",
    "summarize_feed_results",
    "validate_feeds_config",
]


def _now_utc() -> datetime:
    """現在時刻（UTC）を返す。テストからの差し替えを容易にする。"""
    return datetime.now(tz=UTC)


def _collect_env_secrets(webhook_url: str) -> tuple[str, ...]:
    """診断・状態出力から除外すべき環境変数シークレットを収集する。"""
    secrets: list[str] = []
    for var_name in _SENSITIVE_ENV_VARS:
        value = os.environ.get(var_name, "").strip()
        if value and value != webhook_url:
            secrets.append(value)
    return tuple(secrets)


def load_feeds_config() -> dict:
    """feeds.yml を読み込む。"""
    with open(FEEDS_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f)


def validate_feeds_config(config: dict) -> list[str]:
    """feeds.yml の構造を検証する。"""
    errors: list[str] = []
    if not isinstance(config, dict):
        errors.append("config: マッピング形式で定義してください")
        return errors
    feeds = config.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        errors.append("feeds: フィードが定義されていません")
        return errors
    for i, feed in enumerate(feeds):
        if not isinstance(feed, dict):
            errors.append(f"feeds[{i}]: マッピング形式で定義してください")
            continue
        for key in ("name", "url", "company"):
            value = feed.get(key)
            if value is None or value == "":
                errors.append(f"feeds[{i}]: '{key}' が未設定です")
            elif not isinstance(value, str) or not value.strip():
                errors.append(f"feeds[{i}]: '{key}' は空でない文字列で指定してください")
        url = feed.get("url")
        # 認証情報を含み得るため、URLの値はエラーに含めない。
        if isinstance(url, str) and url.strip() and not is_safe_http_url(url, allow_userinfo=True):
            errors.append(f"feeds[{i}]: url が不正です（有効な HTTP(S) URL を指定してください）")
        lang = feed.get("language", "en")
        if lang not in ("en", "ja"):
            errors.append(f"feeds[{i}]: language は 'en' または 'ja' を指定: {lang}")
        if not isinstance(feed.get("skip_keyword_filter", False), bool):
            errors.append(f"feeds[{i}]: skip_keyword_filter は真偽値で指定してください")
    keywords = config.get("keywords")
    if not isinstance(keywords, list) or not keywords:
        errors.append("keywords: キーワードが定義されていません")
    else:
        for i, keyword in enumerate(keywords):
            if not isinstance(keyword, str) or not keyword.strip():
                errors.append(f"keywords[{i}]: 空でない文字列で指定してください")
    return errors


def load_existing_urls(directories: tuple[Path, ...] | None = None) -> set[str]:
    """公開済み・下書き保存済みURLを収集する。"""
    urls: set[str] = set()

    files = [path for directory in (directories or (ENTRIES_DIR, DRAFTS_DIR)) for path in directory.glob("*.md")]
    for md_file in files:
        if md_file.name == "_template.md":
            continue
        try:
            post = frontmatter.load(md_file)
            url = post.metadata.get("url", "")
            if isinstance(url, str) and url:
                urls.add(normalize_url(url))
        except (yaml.YAMLError, OSError) as e:
            logger.warning("%s の読み込みに失敗しました: %s", md_file.name, type(e).__name__)
            continue

    return urls


def matches_keywords(text: str, keywords: list[str]) -> bool:
    """テキストにキーワードが含まれるか判定する（単語境界考慮）。"""
    text_lower = text.lower()
    for keyword in keywords:
        kw = keyword.lower()
        # 英語キーワードは単語境界で検索（日本語キーワードは部分一致のまま）
        if kw.isascii():
            # 区切り文字（スペース、ハイフン等）を柔軟にマッチ
            parts = re.split(r"[\s\-_/]+", kw)
            pattern = r"\b" + r"[\s\-_/]+".join(re.escape(p) for p in parts) + r"\b"
            if re.search(pattern, text_lower, re.ASCII):
                return True
        else:
            if kw in text_lower:
                return True
    return False


def _to_utc_date(value: datetime) -> str:
    """UTCの日付を返す。タイムゾーンのない日時は、実行環境の設定に頼らずUTCとみなす。"""
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.date().isoformat()


def _parse_date_text(text: str) -> str:
    """ISO 8601 / RFC 2822 の日時、または文字列中の日付を YYYY-MM-DD にする。不正なら空文字。"""
    try:
        return _to_utc_date(datetime.fromisoformat(text))
    except (ValueError, OverflowError):
        pass
    match = re.search(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text, re.ASCII)
    if match:
        try:
            return date.fromisoformat(match.group()).isoformat()
        except ValueError:
            return ""
    try:
        return _to_utc_date(parsedate_to_datetime(text))
    except (TypeError, ValueError, IndexError, OverflowError):
        return ""


def parse_published_date(entry: dict) -> str:
    """フィードエントリから公開日をYYYY-MM-DD形式（UTC）で取得する。"""
    # published_parsed が最も一般的
    for date_field in ("published_parsed", "updated_parsed"):
        parsed = entry.get(date_field)
        if parsed:
            try:
                return _to_utc_date(datetime(*parsed[:6], tzinfo=UTC))
            except (TypeError, ValueError):
                continue

    for date_field in ("published", "updated"):
        date_str = entry.get(date_field)
        if isinstance(date_str, str) and (published := _parse_date_text(date_str.strip())):
            return published

    return ""


def get_entry_text(entry: dict) -> str:
    """フィードエントリからフィルタリング対象のテキストを取得する。"""
    # title / summary / description / content / タグ・カテゴリ
    parts = [entry.get("title"), entry.get("summary"), entry.get("description")]
    parts.extend(content.get("value") for content in entry.get("content") or [])
    parts.extend(tag.get("term") for tag in entry.get("tags") or [])
    # 空の <category></category> は term=None になる
    return " ".join(part for part in parts if isinstance(part, str))


def _sanitize_rss_title(title: object) -> str:
    """題名を YAML・1行表示で壊れない文字列にする。空なら代替の題名を返す。"""
    return (sanitize_plain_title(title) if isinstance(title, str) else "") or UNKNOWN_TITLE


def _is_storable_article_url(url: str) -> bool:
    """collect_articles() が保存できるURLかを判定する。

    保存されるのは秘匿化・正規化を済ませた値なので、その値でも有効なことを確かめる。
    1件でも保存できない記事を渡すと、collect_articles() は全件を破棄する。
    """
    return is_safe_http_url(url) and is_safe_http_url(normalize_url(url), require_https=True)


def check_feeds(
    config: dict,
    existing_urls: set[str],
    dry_run: bool = False,
    days_limit: int = 365,
    *,
    today: datetime | None = None,
    feed_outcomes: list[bool] | None = None,
    feed_results: list[dict[str, Any]] | None = None,
    max_retries: int = DEFAULT_FEED_RETRIES,
    retry_backoff_seconds: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict]:
    """全フィードを巡回し、新着QA関連記事とフィード別状態を収集する。"""
    feeds = config.get("feeds", [])
    keywords = config.get("keywords", [])
    new_articles: list[dict] = []

    # 日付フィルタの基準日
    cutoff_date = ((today or _now_utc()) - timedelta(days=days_limit)).date()
    seen_urls = set(existing_urls)
    if not math.isfinite(retry_backoff_seconds) or retry_backoff_seconds < 0:
        raise ValueError("retry_backoff_seconds は 0 以上の有限数値である必要があります")
    bounded_retries = max(0, min(int(max_retries), MAX_FEED_RETRIES))
    max_attempts = bounded_retries + 1

    for feed_config in feeds:
        name = feed_config["name"]
        feed_url = feed_config["url"]
        company = feed_config["company"]
        language = feed_config.get("language", "en")
        skip_filter = feed_config.get("skip_keyword_filter", False)
        safe_feed_url = redact_credentials(feed_url)

        if dry_run:
            logger.info("フィードを取得中: %s (%s)", name, safe_feed_url)

        parsed: Any = None
        status = FEED_STATUS_FAILED
        reason: str | None = None
        http_status: int | None = None
        error_type: str | None = None
        diagnostic = "failed"
        attempts = 0

        # http(s) 以外の文字列を渡すと、feedparser はローカルファイルとして開く。
        fetchable = is_safe_http_url(feed_url, allow_userinfo=True)
        if not fetchable:
            reason = REASON_CONFIG_ERROR
            diagnostic = f"{REASON_CONFIG_ERROR}: URLが不正です"

        for attempt in range(1, max_attempts + 1) if fetchable else ():
            attempts = attempt
            try:
                parsed = feedparser.parse(feed_url, handlers=build_safe_feed_handlers())
            except Exception as e:
                parsed = None
                status = FEED_STATUS_FAILED
                reason = REASON_FETCH_EXCEPTION
                http_status = None
                error_type = type(e).__name__
                diagnostic = f"{REASON_FETCH_EXCEPTION}: {error_type}"
            else:
                status, reason, http_status, error_type, diagnostic = classify_parsed_feed(parsed)

            if status != FEED_STATUS_FAILED:
                break
            if attempt < max_attempts and is_retryable_failure(reason, http_status):
                logger.info(
                    "%s の取得を再試行します (%d/%d): %s",
                    name,
                    attempt + 1,
                    max_attempts,
                    diagnostic,
                )
                if retry_backoff_seconds > 0:
                    sleep_fn(retry_backoff_seconds * attempt)
                continue
            break

        if status == FEED_STATUS_FAILED:
            if reason == REASON_FETCH_EXCEPTION:
                logger.warning("%s の取得に失敗しました: %s", name, error_type)
            elif reason == REASON_HTTP_ERROR and http_status is not None:
                logger.warning("%s の取得に失敗しました: HTTP %d", name, http_status)
            elif reason == REASON_HTTP_ERROR:
                logger.warning("%s の取得に失敗しました: %s", name, error_type or REASON_HTTP_ERROR)
            elif reason == REASON_CONFIG_ERROR:
                logger.warning("%s のURLが不正なため取得しませんでした", name)
            else:
                logger.warning("%s のフィード形式を確認できませんでした", name)
            if feed_outcomes is not None:
                feed_outcomes.append(False)
            if feed_results is not None:
                feed_results.append(
                    {
                        "name": redact_credentials(name),
                        "company": redact_credentials(company),
                        "url": safe_feed_url,
                        "status": FEED_STATUS_FAILED,
                        "entry_count": 0,
                        "new_article_count": 0,
                        "attempts": attempts,
                        "http_status": http_status,
                        "error_type": error_type,
                        "reason": reason,
                        "diagnostic": redact_credentials(diagnostic),
                    }
                )
            continue

        if feed_outcomes is not None:
            feed_outcomes.append(True)

        raw_entries = getattr(parsed, "entries", None)
        entries = raw_entries if isinstance(raw_entries, list) else []
        feed_new_count = 0
        invalid_count = 0
        for entry in entries:
            # 1件の不正な記事で、同じフィードの残りや他のフィードの記事を失わないようにする。
            try:
                link = redact_credentials(entry.get("link") or "")
                if not _is_storable_article_url(link):
                    invalid_count += 1
                    continue

                # 既存エントリとの重複チェック
                normalized_link = normalize_url(link)
                if normalized_link in seen_urls:
                    continue

                # 日付フィルタ（古い記事の除外）
                published = parse_published_date(entry)
                if published and days_limit and date.fromisoformat(published) < cutoff_date:
                    continue

                # QAキーワードフィルタリング（skip_keyword_filter の場合はスキップ）
                if not skip_filter and not matches_keywords(get_entry_text(entry), keywords):
                    continue

                article = {
                    "blog": name,
                    "company": company,
                    "title": _sanitize_rss_title(entry.get("title")),
                    "url": link,
                    "published": published,
                    "language": language,
                }
            except Exception as e:
                logger.debug("%s の記事を処理できませんでした: %s", name, type(e).__name__)
                invalid_count += 1
                continue

            new_articles.append(article)
            seen_urls.add(normalized_link)
            feed_new_count += 1

        if invalid_count:
            logger.warning("%s の不正な記事を %d件 除外しました", name, invalid_count)

        if feed_results is not None:
            feed_results.append(
                {
                    "name": redact_credentials(name),
                    "company": redact_credentials(company),
                    "url": safe_feed_url,
                    "status": status,
                    "entry_count": len(entries),
                    "new_article_count": feed_new_count,
                    "attempts": attempts,
                    "http_status": http_status,
                    "error_type": None,
                    "reason": None,
                    "diagnostic": diagnostic,
                }
            )

        if dry_run:
            logger.info("  → 状態: %s / 新着QA記事: %d件", status, feed_new_count)

    return new_articles


def send_discord_notification(webhook_url: str, articles: list[dict]) -> bool:
    """Discord Webhook にリッチEmbed形式で新着記事を通知する。

    Args:
        webhook_url: Discord Webhook URL
        articles: 新着記事のリスト

    Returns:
        送信成功なら True
    """
    if not articles:
        logger.info("新着記事なし: Discord通知をスキップします")
        return True

    # 10件ずつに分割して送信
    batch_size = 10
    for i in range(0, len(articles), batch_size):
        batch = articles[i : i + batch_size]
        embeds = []
        # 切り詰めで途切れた認証情報は検出できないため、先に秘匿化する。
        for article in redact_data(batch, webhook_url):
            embed = {
                "title": article["title"][:DISCORD_TITLE_LIMIT],
                "color": 5814783,  # QA Knowledge テーマカラー（青紫）
                "fields": [
                    {"name": "企業", "value": article["company"][:DISCORD_FIELD_LIMIT], "inline": True},
                    {"name": "フィード", "value": article["blog"][:DISCORD_FIELD_LIMIT], "inline": True},
                    {"name": "公開日", "value": article["published"] or "不明", "inline": True},
                ],
                "footer": {"text": "QA Knowledge RSS監視"},
            }
            if is_safe_http_url(article["url"]):
                embed["url"] = article["url"]
            embeds.append(embed)

        payload = redact_data(
            {
                "content": f"新着QA関連記事: {len(articles)}件" if i == 0 else None,
                "embeds": embeds,
            },
            webhook_url,
        )

        try:
            resp = requests.post(
                webhook_url,
                data=json.dumps(payload),
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            status = safe_http_status(getattr(getattr(e, "response", None), "status_code", None))
            logger.error(
                "Discord通知の送信に失敗しました: %s (HTTP %s)",
                type(e).__name__,
                status if status is not None else "unknown",
            )
            return False

    logger.info("Discord通知を送信しました: %d件", len(articles))
    return True


def send_discord_failure_notification(
    webhook_url: str,
    *,
    collection: str,
    feed_summary: dict[str, int],
    feed_results: list[dict[str, Any]],
    failure_notification: dict[str, Any],
    extra_secrets: Iterable[str] = (),
) -> bool:
    """Discord Webhook へサニタイズ済みの RSS 障害アラートを送信する。"""
    payload = build_discord_failure_payload(
        collection=collection,
        feed_summary=feed_summary,
        feed_results=feed_results,
        failure_notification=failure_notification,
        webhook_url=webhook_url,
        extra_secrets=extra_secrets,
    )
    try:
        resp = requests.post(
            webhook_url,
            data=json.dumps(payload, ensure_ascii=False),
            headers={"Content-Type": "application/json"},
            timeout=30,
        )
        resp.raise_for_status()
    except requests.exceptions.RequestException as e:
        status = safe_http_status(getattr(getattr(e, "response", None), "status_code", None))
        logger.error(
            "Discord障害通知の送信に失敗しました: %s (HTTP %s)",
            type(e).__name__,
            status if status is not None else "unknown",
        )
        return False

    logger.info("Discord障害通知を送信しました (%s)", collection)
    return True


def format_text(articles: list[dict]) -> str:
    """通常のテキスト形式で出力する。"""
    if not articles:
        return "新着QA関連記事はありません。"

    lines = [f"新着QA関連記事: {len(articles)}件", ""]
    for article in articles:
        lines.append(f"  [{article['blog']}] {article['title']}")
        lines.append(f"    URL: {article['url']}")
        lines.append(f"    公開日: {article['published'] or '不明'}")
        lines.append("")

    return "\n".join(lines)


def format_markdown(articles: list[dict]) -> str:
    """GitHub Issue用のMarkdown形式で出力する。"""
    if not articles:
        return ""

    lines = [
        "## 新着QA関連記事が見つかりました",
        "",
        f"RSSフィード監視により {len(articles)} 件の未収録記事を検出しました。",
        "収録する場合は `python scripts/scaffold.py <URL> --company <企業名>` でエントリを作成してください。",
        "",
        "| ブログ | タイトル | 公開日 |",
        "|--------|---------|--------|",
    ]

    for article in articles:
        title = escape_issue_markdown_cell(article["title"])
        if is_safe_http_url(article["url"]):
            title = f"[{title}]({safe_markdown_url(article['url'])})"
        blog = escape_issue_markdown_cell(article["blog"])
        published = escape_issue_markdown_cell(article["published"] or "-")
        lines.append(f"| {blog} | {title} | {published} |")

    return "\n".join(lines) + "\n"


def _build_status_payload(
    *,
    now: datetime,
    collection: str,
    delivery: str,
    article_count: int,
    exit_code: int,
    allow_partial_feeds: bool,
    feed_results: list[dict[str, Any]],
    failure_notification: dict[str, Any],
    diagnostics: list[str],
    retry_policy: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "timestamp": format_utc_iso(now),
        "collection": collection,
        "delivery": delivery,
        "article_count": article_count,
        "exit_code": exit_code,
        "allow_partial_feeds": allow_partial_feeds,
        "feed_summary": summarize_feed_results(feed_results),
        "feeds": feed_results,
        "retry_policy": retry_policy,
        "failure_notification": failure_notification,
        "diagnostics": diagnostics,
    }


def _dispatch_failure_notification(
    *,
    args: argparse.Namespace,
    webhook_url: str,
    extra_secrets: tuple[str, ...],
    collection: str,
    feed_summary: dict[str, int],
    feed_results: list[dict[str, Any]],
    failure_notification: dict[str, Any],
    next_state: dict[str, Any] | None,
    diagnostics: list[str],
    now: datetime,
    log_missing_webhook: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """障害通知の送信・記録・抑止を実行し、更新後の通知結果とステートを返す。"""
    if not failure_notification["should_notify"]:
        logger.info("同一障害の通知を抑止しました: %s", failure_notification["decision"])
        return failure_notification, next_state

    if args.dry_run:
        logger.info("dry-run: 障害通知をスキップします")
        return apply_notification_outcome(
            failure_notification,
            next_state,
            status="dry_run",
            notified=False,
            now=now,
        )

    if args.notify == "discord":
        if not webhook_url:
            if log_missing_webhook:
                logger.error("DISCORD_WEBHOOK_URL が未設定です。Discord障害通知は完了していません")
                diagnostics.append("missing_configuration: DISCORD_WEBHOOK_URL")
            return apply_notification_outcome(
                failure_notification,
                next_state,
                status="missing_configuration",
                notified=False,
                now=now,
            )
        sent = send_discord_failure_notification(
            webhook_url,
            collection=collection,
            feed_summary=feed_summary,
            feed_results=feed_results,
            failure_notification=failure_notification,
            extra_secrets=extra_secrets,
        )
        return apply_notification_outcome(
            failure_notification,
            next_state,
            status="sent" if sent else "failed",
            notified=sent,
            now=now,
        )

    return apply_notification_outcome(
        failure_notification,
        next_state,
        status="recorded",
        notified=True,
        now=now,
    )


def _persist_failure_state(
    *,
    args: argparse.Namespace,
    next_state: dict[str, Any] | None,
    webhook_url: str,
    extra_secrets: tuple[str, ...],
    diagnostics: list[str],
) -> bool:
    """dry-run でない場合に障害通知ステートを原子的に保存する。成功なら True。"""
    if args.dry_run or args.failure_state_file is None or next_state is None:
        return True
    try:
        atomic_write_json(
            args.failure_state_file,
            next_state,
            webhook_url=webhook_url,
            extra_secrets=extra_secrets,
        )
    except Exception as exc:
        logger.error("障害通知ステートの書き込みに失敗しました: %s", type(exc).__name__)
        diagnostics.append(f"failure_state_write_error: {type(exc).__name__}")
        return False
    return True


def main() -> int:
    def non_negative_int(value: str) -> int:
        """非負整数のバリデータ。"""
        n = int(value)
        if n < 0:
            raise argparse.ArgumentTypeError(f"0以上の整数を指定してください: {value}")
        return n

    def non_negative_float(value: str) -> float:
        """非負の有限浮動小数点数のバリデータ。"""
        n = float(value)
        if not math.isfinite(n) or n < 0:
            raise argparse.ArgumentTypeError(f"0以上の有限な数値を指定してください: {value}")
        return n

    def bounded_retries(value: str) -> int:
        """リトライ回数のバリデータ（0..MAX_FEED_RETRIES）。"""
        n = int(value)
        if n < 0 or n > MAX_FEED_RETRIES:
            raise argparse.ArgumentTypeError(f"0から{MAX_FEED_RETRIES}の整数を指定してください: {value}")
        return n

    parser = argparse.ArgumentParser(description="RSSフィードを巡回し、未収録のQA関連記事を検出する。")
    parser.add_argument(
        "--format",
        choices=["text", "markdown", "json"],
        default="text",
        help="出力形式（デフォルト: text）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="各フィードの取得状況を表示する（通知送信・状態更新は行わない）",
    )
    parser.add_argument(
        "--days",
        type=non_negative_int,
        default=365,
        help="この日数以内の記事のみ対象（デフォルト: 365）",
    )
    parser.add_argument(
        "--notify",
        choices=["discord"],
        default=None,
        help="通知先（discord: Discord Webhook で通知）",
    )
    parser.add_argument(
        "--allow-partial-feeds",
        action="store_true",
        help="一部フィードが失敗しても取得済み記事を収集処理へ渡す（全件失敗は常に失敗扱い）",
    )
    parser.add_argument("--github-output", type=Path, help="GitHub Actionsの件数・新着判定の出力先")
    parser.add_argument(
        "--status-file",
        type=Path,
        help="収集・配信・障害判定の機械可読ステータスJSON出力先（認証情報を含まない）",
    )
    parser.add_argument(
        "--failure-state-file",
        type=Path,
        help="同一障害の通知重複抑止用ステートJSONファイル（原子的書込）",
    )
    parser.add_argument(
        "--failure-cooldown-hours",
        type=non_negative_int,
        default=DEFAULT_FAILURE_COOLDOWN_HOURS,
        help=f"同一障害の再通知クールダウン時間（デフォルト: {DEFAULT_FAILURE_COOLDOWN_HOURS}時間）",
    )
    parser.add_argument(
        "--max-failure-notifications",
        type=non_negative_int,
        default=None,
        help="同一障害あたりの最大連続通知回数（未指定時はクールダウン間隔ごとに通知）",
    )
    parser.add_argument(
        "--feed-retries",
        type=bounded_retries,
        default=DEFAULT_FEED_RETRIES,
        help=f"一時障害時のフィード単位リトライ回数（0〜{MAX_FEED_RETRIES}、デフォルト: {DEFAULT_FEED_RETRIES}）",
    )
    parser.add_argument(
        "--retry-backoff-seconds",
        type=non_negative_float,
        default=0.0,
        help="リトライ間の待機秒数（デフォルト: 0.0）",
    )
    args = parser.parse_args()

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    extra_secrets = _collect_env_secrets(webhook_url)
    handler = CredentialRedactingStreamHandler(sys.stderr)
    handler.setFormatter(CredentialRedactingFormatter(webhook_url, extra_secrets=extra_secrets))
    logging.basicConfig(
        level=logging.DEBUG if args.dry_run else logging.INFO,
        handlers=[handler],
        force=True,
    )

    now = _now_utc()
    retry_policy = {
        "feed_retries": args.feed_retries,
        "retry_backoff_seconds": args.retry_backoff_seconds,
        "failure_cooldown_hours": args.failure_cooldown_hours,
        "max_failure_notifications": args.max_failure_notifications,
    }
    collection = COLLECTION_FAILED
    delivery = "not_attempted" if args.notify else "not_requested"
    article_count = 0
    exit_code = 0
    feed_results: list[dict[str, Any]] = []
    diagnostics: list[str] = []
    failure_notification: dict[str, Any] = {
        "required": False,
        "should_notify": False,
        "decision": "no_failure",
        "status": "not_needed",
        "fingerprint": None,
        "consecutive_occurrences": 0,
        "notification_count": 0,
        "cooldown_hours": args.failure_cooldown_hours,
        "next_eligible_at": None,
    }

    def finalize_and_write_status() -> int:
        nonlocal exit_code
        if args.status_file is not None:
            payload = _build_status_payload(
                now=now,
                collection=collection,
                delivery=delivery,
                article_count=article_count,
                exit_code=exit_code,
                allow_partial_feeds=args.allow_partial_feeds,
                feed_results=feed_results,
                failure_notification=failure_notification,
                diagnostics=diagnostics,
                retry_policy=retry_policy,
            )
            try:
                atomic_write_json(
                    args.status_file,
                    payload,
                    webhook_url=webhook_url,
                    extra_secrets=extra_secrets,
                )
            except Exception as exc:
                logger.error("ステータスファイルの書き込みに失敗しました: %s", type(exc).__name__)
                exit_code = 1
        return exit_code

    try:
        config = load_feeds_config()
        errors = validate_feeds_config(config)
        if errors:
            for err in errors:
                safe_err = redact_credentials(err, webhook_url, extra_secrets=extra_secrets)
                logger.error("設定エラー: %s", safe_err)
                diagnostics.append(f"{REASON_CONFIG_ERROR}: {safe_err}")
            collection = COLLECTION_FAILED
            delivery = "not_attempted" if args.notify else "not_requested"
            exit_code = 1
            failure_notification = {
                **failure_notification,
                "required": True,
                "should_notify": False,
                "decision": "config_error",
                "status": "not_attempted",
                "fingerprint": compute_failure_fingerprint(COLLECTION_FAILED, [], error_detail=REASON_CONFIG_ERROR),
            }
            return finalize_and_write_status()

        existing_urls = load_existing_urls()
        if args.dry_run:
            logger.info("既存エントリ: %d件", len(existing_urls))

        feed_outcomes: list[bool] = []
        articles = check_feeds(
            config,
            existing_urls,
            dry_run=args.dry_run,
            days_limit=args.days,
            today=now,
            feed_outcomes=feed_outcomes,
            feed_results=feed_results,
            max_retries=args.feed_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
        )
        collection = determine_collection_status(feed_results, fallback_article_count=len(articles))
        feed_summary = summarize_feed_results(feed_results)

        for item in feed_results:
            if item["status"] == FEED_STATUS_FAILED:
                diagnostics.append(f"{item['name']}: {item['diagnostic']}")

        state, state_error = load_failure_state(args.failure_state_file)
        if state_error is not None:
            logger.error("障害通知ステートの読み込みに失敗しました: %s", state_error)
            diagnostics.append(f"failure_state_error: {state_error}")

        failure_notification, next_state = evaluate_failure_notification(
            collection,
            feed_results,
            state=state,
            state_error=state_error,
            now=now,
            cooldown_hours=args.failure_cooldown_hours,
            max_notifications=args.max_failure_notifications,
        )

        # 全件失敗は fail-closed: 新着0件の正常終了として絶対に扱わない（--allow-partial-feeds でも非ゼロ）
        if collection == COLLECTION_ALL_FAILED:
            logger.error("全フィードの取得に失敗しました")
            diagnostics.append("全フィードの取得に失敗しました")
            delivery = "not_attempted" if args.notify else "not_requested"
            exit_code = 1
            failure_notification, next_state = _dispatch_failure_notification(
                args=args,
                webhook_url=webhook_url,
                extra_secrets=extra_secrets,
                collection=collection,
                feed_summary=feed_summary,
                feed_results=feed_results,
                failure_notification=failure_notification,
                next_state=next_state,
                diagnostics=diagnostics,
                now=now,
                log_missing_webhook=True,
            )
            _persist_failure_state(
                args=args,
                next_state=next_state,
                webhook_url=webhook_url,
                extra_secrets=extra_secrets,
                diagnostics=diagnostics,
            )
            return finalize_and_write_status()

        # 一部失敗 / 全件成功 / 全件空: 取得できた記事は独立してレポート・通知する
        safe_articles = [
            {
                key: redact_credentials(value, webhook_url, extra_secrets=extra_secrets)
                if isinstance(value, str)
                else value
                for key, value in article.items()
            }
            for article in articles
        ]
        # 環境変数の秘密値を伏せた結果、保存できないURLになった記事を除く。
        storable_articles = [article for article in safe_articles if _is_storable_article_url(article["url"])]
        if len(storable_articles) < len(safe_articles):
            logger.warning("不正な記事を %d件 除外しました", len(safe_articles) - len(storable_articles))
        safe_articles = storable_articles
        article_count = len(safe_articles)

        if args.format == "json":
            output = json.dumps(safe_articles, ensure_ascii=False)
        elif args.format == "markdown":
            output = format_markdown(safe_articles)
        else:
            output = format_text(safe_articles)
        if output:
            # JSON のエスケープ後に置換すると構文が壊れるため、フィールドごとに秘匿化済み。
            print(output)

        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as stream:
                stream.write(f"article_count={article_count}\nhas_new_articles={str(bool(article_count)).lower()}\n")

        partial = collection == COLLECTION_PARTIAL_FAILURE
        if partial:
            logger.warning("一部フィードの取得に失敗しました")
            diagnostics.append(
                f"一部フィードの取得に失敗しました (failed={feed_summary['failed']}/{feed_summary['total']})"
            )

        exit_code = 1 if (partial and not args.allow_partial_feeds) else 0
        if state_error is not None:
            exit_code = 1

        # 記事通知（独立した配信経路を維持）
        if args.notify == "discord":
            if args.dry_run:
                logger.info("dry-run: Discord通知をスキップします")
                delivery = "dry_run"
            elif not webhook_url:
                logger.error("DISCORD_WEBHOOK_URL が未設定です。Discord配信は完了していません")
                diagnostics.append("missing_configuration: DISCORD_WEBHOOK_URL")
                delivery = "missing_configuration"
                exit_code = 1
            elif not safe_articles:
                delivery = "no_articles"
            elif send_discord_notification(webhook_url, safe_articles):
                delivery = "sent"
            else:
                # 通知はベストエフォート。永続的な記録は Issue 側にあるため、送信失敗はジョブの成否に影響させない。
                logger.warning("Discord通知の送信に失敗しましたが、通知失敗はジョブの成否に影響しません")
                delivery = "failed"
        else:
            delivery = "not_requested"

        # 一部失敗の障害通知（クールダウン・フィンガープリントで重複抑止）
        if partial:
            failure_notification, next_state = _dispatch_failure_notification(
                args=args,
                webhook_url=webhook_url,
                extra_secrets=extra_secrets,
                collection=collection,
                feed_summary=feed_summary,
                feed_results=feed_results,
                failure_notification=failure_notification,
                next_state=next_state,
                diagnostics=diagnostics,
                now=now,
                log_missing_webhook=False,
            )

        if not _persist_failure_state(
            args=args,
            next_state=next_state,
            webhook_url=webhook_url,
            extra_secrets=extra_secrets,
            diagnostics=diagnostics,
        ):
            exit_code = 1

        return finalize_and_write_status()
    except Exception as exc:
        # サードパーティの例外本文や traceback を Actions ログへ渡さない。
        err_name = type(exc).__name__
        logger.error("RSS処理に失敗しました: %s", err_name)
        collection = COLLECTION_FAILED
        delivery = "not_attempted" if args.notify else "not_requested"
        exit_code = 1
        diagnostics.append(f"{REASON_UNEXPECTED_ERROR}: {err_name}")
        failure_notification = {
            **failure_notification,
            "required": True,
            "should_notify": False,
            "decision": "unexpected_error",
            "status": "not_attempted",
            "fingerprint": compute_failure_fingerprint(
                COLLECTION_FAILED,
                feed_results,
                error_detail=f"{REASON_UNEXPECTED_ERROR}:{err_name}",
            ),
        }
        return finalize_and_write_status()


if __name__ == "__main__":
    sys.exit(main())
