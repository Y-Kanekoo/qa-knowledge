"""RSS収集状態（全件成功・一部失敗・全件失敗・全件空）と障害通知抑止の unit / integration テスト。"""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import feedparser
import pytest
import requests

from scripts import check_rss
from scripts._rss_status import (
    COLLECTION_ALL_EMPTY,
    COLLECTION_ALL_FAILED,
    COLLECTION_ALL_SUCCEEDED,
    COLLECTION_PARTIAL_FAILURE,
    FEED_STATUS_EMPTY,
    FEED_STATUS_FAILED,
    FEED_STATUS_SUCCEEDED,
    REASON_FETCH_EXCEPTION,
    REASON_HTTP_ERROR,
    REASON_INVALID_FEED,
    apply_notification_outcome,
    atomic_write_json,
    classify_parsed_feed,
    compute_failure_fingerprint,
    determine_collection_status,
    empty_failure_state,
    evaluate_failure_notification,
    load_failure_state,
)
from scripts._safe_logging import redact_credentials, redact_data
from tests.test_safe_logging import FAKE_TOKEN, FAKE_WEBHOOK

# scan_secrets.py の誤検知を避けるため合成トークンは結合して構築する。
FAKE_SLACK_SECRET = "T00000000/" + "B00000000/" + "SyntheticSlackToken99999"
FAKE_SLACK_WEBHOOK = "https://hooks.slack.com/services/" + FAKE_SLACK_SECRET
FAKE_BEARER = "synthetic_bearer_token_not_real_123456"
FAKE_API_KEY = "synthetic_api_key_not_real_987654"
FAKE_GH_TOKEN = "ghp_" + "SyntheticGitHubToken0123456789abcdef"
FAKE_URL_PASS = "synthetic_feed_pass_777"

BASE_TIME = datetime(2026, 12, 27, 9, 0, 0, tzinfo=UTC)


def _rss_entry(title: str, url: str, published: str = "2026-12-26") -> dict:
    return {"title": title, "link": url, "summary": title, "published": published}


def _parsed_succeeded(entries: list[dict], *, status: int = 200, bozo: bool = False) -> SimpleNamespace:
    return SimpleNamespace(status=status, version="rss20", bozo=bozo, entries=entries)


def _parsed_empty(*, status: int = 200, version: str = "rss20") -> SimpleNamespace:
    return SimpleNamespace(status=status, version=version, bozo=False, entries=[])


def _parsed_http_error(status: int) -> SimpleNamespace:
    return SimpleNamespace(status=status, version="", bozo=True, entries=[])


def _parsed_invalid(*, bozo: bool = True, version: str = "", exc: Exception | None = None) -> SimpleNamespace:
    return SimpleNamespace(status=200, version=version, bozo=bozo, bozo_exception=exc, entries=[])


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *options: str,
    config: dict,
    output_format: str = "markdown",
    webhook_url: str = FAKE_WEBHOOK,
    now: datetime = BASE_TIME,
    github_output: Path | None = None,
) -> tuple[int, Path]:
    gh_out = github_output or (tmp_path / "github_output")
    argv = [
        "check_rss.py",
        "--format",
        output_format,
        "--github-output",
        str(gh_out),
        *options,
    ]
    monkeypatch.setattr("sys.argv", argv)
    if webhook_url:
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", webhook_url)
    else:
        monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(check_rss, "load_feeds_config", lambda: config)
    monkeypatch.setattr(check_rss, "load_existing_urls", lambda: set())
    monkeypatch.setattr(check_rss, "_now_utc", lambda: now)

    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        code = check_rss.main()
    finally:
        for handler in root.handlers:
            if handler not in handlers:
                handler.close()
        root.handlers = handlers
        root.setLevel(level)
    return code, gh_out


# ==========================================================
# 1. Unit テスト: フィード別の取得成功・取得失敗・有効な空フィードの区別
# ==========================================================


class TestFeedClassificationUnit:
    """フィード単位の succeeded / empty / failed 判定を検証する。"""

    def test_実RSS20の有効エントリありはsucceededと判定される(self):
        xml = (
            '<rss version="2.0"><channel><title>QA Blog</title>'
            "<item><title>Testing Guide</title><link>https://example.invalid/a</link></item>"
            "</channel></rss>"
        )
        parsed = feedparser.parse(xml)
        status, reason, http_status, error_type, diagnostic = classify_parsed_feed(parsed)
        assert status == FEED_STATUS_SUCCEEDED
        assert reason is None
        assert http_status is None
        assert error_type is None
        assert diagnostic == "ok"

    @pytest.mark.parametrize(
        "xml",
        [
            '<rss version="2.0"><channel><title>Empty RSS</title></channel></rss>',
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty Atom</title></feed>',
        ],
    )
    def test_実RSSとAtomの有効な空フィードはemptyと判定される(self, xml: str):
        parsed = feedparser.parse(xml)
        status, reason, http_status, error_type, diagnostic = classify_parsed_feed(parsed)
        assert status == FEED_STATUS_EMPTY
        assert reason is None
        assert http_status is None
        assert error_type is None
        assert diagnostic == "valid_empty_feed"

    @pytest.mark.parametrize(
        "raw_body",
        [
            "",
            "<html><body><h1>503 Service Unavailable</h1></body></html>",
            "<rss version='2.0'><channel><unclosed>",
        ],
    )
    def test_空ボディやHTMLや壊れたXMLはfailedと判定される(self, raw_body: str):
        parsed = feedparser.parse(raw_body)
        status, reason, _, _, diagnostic = classify_parsed_feed(parsed)
        assert status == FEED_STATUS_FAILED
        assert reason == REASON_INVALID_FEED
        assert diagnostic.startswith(REASON_INVALID_FEED)

    @pytest.mark.parametrize("code", [400, 403, 404, 429, 500, 503])
    def test_HTTPエラーはfailedと判定される(self, code: int):
        status, reason, http_status, error_type, diagnostic = classify_parsed_feed(_parsed_http_error(code))
        assert status == FEED_STATUS_FAILED
        assert reason == REASON_HTTP_ERROR
        assert http_status == code
        assert error_type is None
        assert diagnostic == f"http_error: HTTP {code}"

    def test_bozoでもエントリ復旧できた場合はsucceededかつ警告診断になる(self):
        parsed = _parsed_succeeded([_rss_entry("QA test", "https://example.invalid/1")], bozo=True)
        status, reason, _, _, diagnostic = classify_parsed_feed(parsed)
        assert status == FEED_STATUS_SUCCEEDED
        assert reason is None
        assert diagnostic == "ok_with_parse_warning"

    def test_HTTPステータス偽装サブクラスから秘密情報が漏れない(self):
        class SecretStatus(int):
            def __str__(self) -> str:
                return FAKE_WEBHOOK

        parsed = SimpleNamespace(status=SecretStatus(503), version="", bozo=True, entries=[])
        status, reason, http_status, _, diagnostic = classify_parsed_feed(parsed)
        assert status == FEED_STATUS_FAILED
        assert reason == REASON_INVALID_FEED
        assert http_status is None
        assert FAKE_TOKEN not in diagnostic

    def test_check_feedsがsucceededとemptyとfailedをフィード別に記録する(self, monkeypatch: pytest.MonkeyPatch):
        config = {
            "feeds": [
                {"name": "Matched Feed", "url": "https://example.invalid/matched", "company": "A"},
                {"name": "Unmatched Feed", "url": "https://example.invalid/unmatched", "company": "B"},
                {"name": "Empty Feed", "url": "https://example.invalid/empty", "company": "C"},
                {"name": "Error Feed", "url": "https://example.invalid/err", "company": "D"},
                {"name": "Http503 Feed", "url": "https://example.invalid/503", "company": "E"},
                {"name": "Broken Feed", "url": "https://example.invalid/broken", "company": "F"},
            ],
            "keywords": ["testing"],
        }
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("QA testing guide", "https://example.invalid/post-1")]),
                    _parsed_succeeded([_rss_entry("Cooking recipe", "https://example.invalid/post-2")]),
                    _parsed_empty(),
                    TimeoutError(FAKE_WEBHOOK),
                    _parsed_http_error(503),
                    _parsed_invalid(exc=ValueError(FAKE_WEBHOOK)),
                ]
            ),
        )
        outcomes: list[bool] = []
        feed_results: list[dict] = []
        articles = check_rss.check_feeds(
            config,
            set(),
            days_limit=30,
            today=BASE_TIME,
            feed_outcomes=outcomes,
            feed_results=feed_results,
        )

        assert len(articles) == 1
        assert outcomes == [True, True, True, False, False, False]
        by_name = {item["name"]: item for item in feed_results}

        assert by_name["Matched Feed"]["status"] == FEED_STATUS_SUCCEEDED
        assert by_name["Matched Feed"]["entry_count"] == 1
        assert by_name["Matched Feed"]["new_article_count"] == 1

        # キーワード不一致で新着0件でも、フィード自体は有効な記事を持っていたため succeeded
        assert by_name["Unmatched Feed"]["status"] == FEED_STATUS_SUCCEEDED
        assert by_name["Unmatched Feed"]["entry_count"] == 1
        assert by_name["Unmatched Feed"]["new_article_count"] == 0

        assert by_name["Empty Feed"]["status"] == FEED_STATUS_EMPTY
        assert by_name["Empty Feed"]["entry_count"] == 0
        assert by_name["Empty Feed"]["new_article_count"] == 0

        assert by_name["Error Feed"]["status"] == FEED_STATUS_FAILED
        assert by_name["Error Feed"]["reason"] == REASON_FETCH_EXCEPTION
        assert by_name["Error Feed"]["error_type"] == "TimeoutError"

        assert by_name["Http503 Feed"]["status"] == FEED_STATUS_FAILED
        assert by_name["Http503 Feed"]["reason"] == REASON_HTTP_ERROR
        assert by_name["Http503 Feed"]["http_status"] == 503

        assert by_name["Broken Feed"]["status"] == FEED_STATUS_FAILED
        assert by_name["Broken Feed"]["reason"] == REASON_INVALID_FEED
        assert by_name["Broken Feed"]["error_type"] == "ValueError"
        assert FAKE_TOKEN not in json.dumps(feed_results, ensure_ascii=False)

    def test_一時障害のみリトライし恒久エラーはリトライしない(self, monkeypatch: pytest.MonkeyPatch):
        config = {
            "feeds": [
                {"name": "Transient", "url": "https://example.invalid/transient", "company": "A"},
                {"name": "NotFound", "url": "https://example.invalid/404", "company": "B"},
                {"name": "BrokenXml", "url": "https://example.invalid/broken", "company": "C"},
            ],
            "keywords": ["testing"],
        }
        sleeps: list[float] = []
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    TimeoutError("transient"),
                    _parsed_http_error(503),
                    _parsed_succeeded([_rss_entry("QA testing", "https://example.invalid/ok")]),
                    _parsed_http_error(404),
                    _parsed_invalid(),
                ]
            ),
        )
        feed_results: list[dict] = []
        articles = check_rss.check_feeds(
            config,
            set(),
            days_limit=30,
            today=BASE_TIME,
            feed_results=feed_results,
            max_retries=2,
            retry_backoff_seconds=1.5,
            sleep_fn=sleeps.append,
        )

        assert len(articles) == 1
        assert sleeps == [1.5, 3.0]
        by_name = {item["name"]: item for item in feed_results}
        assert by_name["Transient"]["status"] == FEED_STATUS_SUCCEEDED
        assert by_name["Transient"]["attempts"] == 3
        assert by_name["NotFound"]["status"] == FEED_STATUS_FAILED
        assert by_name["NotFound"]["attempts"] == 1
        assert by_name["BrokenXml"]["status"] == FEED_STATUS_FAILED
        assert by_name["BrokenXml"]["attempts"] == 1


# ==========================================================
# 2. Unit テスト: 収集ステータス判定・フィンガープリント・抑止ポリシー・サニタイズ
# ==========================================================


class TestStatusPolicyAndRedactionUnit:
    """収集状態・フィンガープリント・クールダウン・シークレット無害化の単体テスト。"""

    def test_collection_statusの4状態と混在ケースを正確に分類する(self):
        ok = {"status": FEED_STATUS_SUCCEEDED}
        empty = {"status": FEED_STATUS_EMPTY}
        fail = {"status": FEED_STATUS_FAILED}

        assert determine_collection_status([ok, ok]) == COLLECTION_ALL_SUCCEEDED
        assert determine_collection_status([ok, empty]) == COLLECTION_ALL_SUCCEEDED
        assert determine_collection_status([empty, empty]) == COLLECTION_ALL_EMPTY
        assert determine_collection_status([ok, fail]) == COLLECTION_PARTIAL_FAILURE
        assert determine_collection_status([empty, fail]) == COLLECTION_PARTIAL_FAILURE
        assert determine_collection_status([ok, empty, fail]) == COLLECTION_PARTIAL_FAILURE
        assert determine_collection_status([fail, fail]) == COLLECTION_ALL_FAILED

    def test_フィンガープリントは順序非依存かつ障害内容変化で切り替わる(self):
        f1 = {
            "name": "Feed A",
            "url": "https://" + "user:" + FAKE_URL_PASS + f"@example.invalid/a?api_key={FAKE_API_KEY}",
            "status": FEED_STATUS_FAILED,
            "reason": REASON_HTTP_ERROR,
            "http_status": 503,
            "error_type": None,
        }
        f2 = {
            "name": "Feed B",
            "url": "https://example.invalid/b",
            "status": FEED_STATUS_FAILED,
            "reason": REASON_FETCH_EXCEPTION,
            "http_status": None,
            "error_type": "TimeoutError",
        }
        fp_ab = compute_failure_fingerprint(COLLECTION_ALL_FAILED, [f1, f2])
        fp_ba = compute_failure_fingerprint(COLLECTION_ALL_FAILED, [f2, f1])
        fp_partial = compute_failure_fingerprint(COLLECTION_PARTIAL_FAILURE, [f1, f2])
        fp_404 = compute_failure_fingerprint(COLLECTION_ALL_FAILED, [{**f1, "http_status": 404}, f2])

        assert fp_ab is not None
        assert fp_ab == fp_ba
        assert fp_ab != fp_partial
        assert fp_ab != fp_404
        assert compute_failure_fingerprint(COLLECTION_ALL_SUCCEEDED, []) is None
        assert compute_failure_fingerprint(COLLECTION_ALL_EMPTY, []) is None

    def test_クールダウンと上限回数と復旧後の再通知を正しく制御する(self):
        failed = [
            {
                "name": "Feed A",
                "url": "https://example.invalid/a",
                "status": FEED_STATUS_FAILED,
                "reason": REASON_HTTP_ERROR,
                "http_status": 503,
                "error_type": None,
            }
        ]
        # 1回目: 新規障害 -> 通知する
        plan1, state1 = evaluate_failure_notification(
            COLLECTION_ALL_FAILED,
            failed,
            state=empty_failure_state(),
            state_error=None,
            now=BASE_TIME,
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan1["should_notify"] is True
        assert plan1["decision"] == "notify_new"
        plan1, state1 = apply_notification_outcome(plan1, state1, status="sent", notified=True, now=BASE_TIME)
        assert plan1["notification_count"] == 1

        # 2回目（+2h）: クールダウン内 -> 抑止
        plan2, state2 = evaluate_failure_notification(
            COLLECTION_ALL_FAILED,
            failed,
            state=state1,
            state_error=None,
            now=BASE_TIME + timedelta(hours=2),
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan2["should_notify"] is False
        assert plan2["decision"] == "suppressed_cooldown"
        assert plan2["consecutive_occurrences"] == 2
        assert plan2["notification_count"] == 1

        # 3回目（+24h）: クールダウン経過 -> 再通知
        t3 = BASE_TIME + timedelta(hours=24)
        plan3, state3 = evaluate_failure_notification(
            COLLECTION_ALL_FAILED,
            failed,
            state=state2,
            state_error=None,
            now=t3,
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan3["should_notify"] is True
        assert plan3["decision"] == "notify_cooldown_elapsed"
        plan3, state3 = apply_notification_outcome(plan3, state3, status="sent", notified=True, now=t3)
        assert plan3["notification_count"] == 2

        # 4回目（+48h）: 最大通知回数(2)到達 -> 抑止
        plan4, state4 = evaluate_failure_notification(
            COLLECTION_ALL_FAILED,
            failed,
            state=state3,
            state_error=None,
            now=BASE_TIME + timedelta(hours=48),
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan4["should_notify"] is False
        assert plan4["decision"] == "suppressed_max_notifications"

        # 5回目: 復旧 -> active_failure クリア
        t5 = BASE_TIME + timedelta(hours=49)
        plan5, state5 = evaluate_failure_notification(
            COLLECTION_ALL_SUCCEEDED,
            [{"name": "Feed A", "status": FEED_STATUS_SUCCEEDED}],
            state=state4,
            state_error=None,
            now=t5,
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan5["decision"] == "no_failure"
        assert state5 is not None
        assert state5["active_failure"] is None
        assert state5["last_recovered_at"] is not None

        # 6回目: 復旧後に再発 -> 新規障害として通知再開
        plan6, _ = evaluate_failure_notification(
            COLLECTION_ALL_FAILED,
            failed,
            state=state5,
            state_error=None,
            now=BASE_TIME + timedelta(hours=50),
            cooldown_hours=24,
            max_notifications=2,
        )
        assert plan6["should_notify"] is True
        assert plan6["decision"] == "notify_new"
        assert plan6["consecutive_occurrences"] == 1

    def test_原子書込は一時ファイルを残さず破損ステートを安全に検出する(self, tmp_path: Path):
        target = tmp_path / "nested" / "state.json"
        atomic_write_json(
            target,
            {
                "webhook": FAKE_WEBHOOK,
                "slack": FAKE_SLACK_WEBHOOK,
                "header": f"Authorization: Bearer {FAKE_BEARER}",
            },
            webhook_url=FAKE_WEBHOOK,
        )
        assert target.exists()
        assert list(target.parent.glob("*.tmp")) == []
        raw_text = target.read_text(encoding="utf-8")
        assert FAKE_TOKEN not in raw_text
        assert FAKE_SLACK_SECRET not in raw_text
        assert FAKE_BEARER not in raw_text

        corrupt = tmp_path / "corrupt.json"
        corrupt.write_text("{broken json", encoding="utf-8")
        loaded, err = load_failure_state(corrupt)
        assert loaded is None
        assert err == "invalid_failure_state"

    def test_Webhook_APIトークン_認証ヘッダ_URL認証情報を全てサニタイズする(self):
        payload = {
            "discord": FAKE_WEBHOOK,
            "slack": FAKE_SLACK_WEBHOOK,
            "auth_header": f"Authorization: Bearer {FAKE_BEARER}",
            "api_key_header": f"X-API-Key: {FAKE_API_KEY}",
            "github": f"token={FAKE_GH_TOKEN}",
            "url_creds": "https://"
            + "qauser:"
            + FAKE_URL_PASS
            + f"@example.invalid/feed?api_key={FAKE_API_KEY}&source=rss",
        }
        sanitized = redact_data(payload, FAKE_WEBHOOK)
        dumped = json.dumps(sanitized, ensure_ascii=False)
        for secret in (FAKE_TOKEN, FAKE_SLACK_SECRET, FAKE_BEARER, FAKE_API_KEY, FAKE_GH_TOKEN, FAKE_URL_PASS):
            assert secret not in dumped
        assert "source=rss" in sanitized["url_creds"]
        assert (
            redact_credentials("https://example.com/articles?source=rss") == "https://example.com/articles?source=rss"
        )


# ==========================================================
# 3. Integration テスト: 全件成功・一部失敗・全件失敗・全件空・独立通知・抑止
# ==========================================================


class TestRssCollectionIntegration:
    """check_rss.main() を通した4状態・独立通知・fail-closed・抑止の統合テスト。"""

    TWO_FEEDS = {
        "feeds": [
            {"name": "Feed A", "url": "https://example.invalid/a", "company": "CompA"},
            {"name": "Feed B", "url": "https://example.invalid/b", "company": "CompB"},
        ],
        "keywords": ["testing"],
    }

    def test_全件成功はexit0で記事を通知し状態JSONにall_succeededを記録する(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "failure_state.json"
        # 事前の障害状態を用意し、全件成功で復旧クリアされることも確認
        atomic_write_json(
            state_path,
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "prev-fp",
                    "collection": COLLECTION_ALL_FAILED,
                    "first_seen_at": "2026-12-26T09:00:00Z",
                    "last_seen_at": "2026-12-26T09:00:00Z",
                    "last_notified_at": "2026-12-26T09:00:00Z",
                    "consecutive_occurrences": 1,
                    "notification_count": 1,
                    "failed_feeds": ["Feed A", "Feed B"],
                },
                "last_recovered_at": None,
            },
        )
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("Testing A", "https://example.invalid/post-a")]),
                    _parsed_succeeded([_rss_entry("Testing B", "https://example.invalid/post-b")]),
                ]
            ),
        )
        ok_resp = Mock()
        ok_resp.raise_for_status.return_value = None
        post = Mock(return_value=ok_resp)
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
        )
        out, err = capsys.readouterr()

        assert code == 0
        assert "https://example.invalid/post-a" in out
        assert "https://example.invalid/post-b" in out
        assert gh_out.read_text(encoding="utf-8") == "article_count=2\nhas_new_articles=true\n"
        post.assert_called_once()

        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_ALL_SUCCEEDED
        assert status["delivery"] == "sent"
        assert status["article_count"] == 2
        assert status["exit_code"] == 0
        assert status["feed_summary"] == {"total": 2, "succeeded": 2, "empty": 0, "failed": 0}
        assert status["failure_notification"]["decision"] == "no_failure"

        recovered_state = json.loads(state_path.read_text(encoding="utf-8"))
        assert recovered_state["active_failure"] is None
        assert recovered_state["last_recovered_at"] == "2026-12-27T09:00:00Z"
        assert FAKE_TOKEN not in out + err + status_path.read_text(encoding="utf-8")

    def test_全件空はexit0でall_emptyとなり全件失敗と明確に区別される(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_empty(version="rss20"), _parsed_empty(version="atom10")]),
        )
        post = Mock(side_effect=AssertionError("空フィードでは送信しない"))
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            config=self.TWO_FEEDS,
        )
        out, _ = capsys.readouterr()

        assert code == 0
        assert out == ""
        assert gh_out.read_text(encoding="utf-8") == "article_count=0\nhas_new_articles=false\n"
        post.assert_not_called()

        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_ALL_EMPTY
        assert status["delivery"] == "no_articles"
        assert status["article_count"] == 0
        assert status["exit_code"] == 0
        assert status["feed_summary"] == {"total": 2, "succeeded": 0, "empty": 2, "failed": 0}
        assert [f["status"] for f in status["feeds"]] == [FEED_STATUS_EMPTY, FEED_STATUS_EMPTY]
        assert status["failure_notification"]["required"] is False

    def test_一部失敗でも成功記事の独立した通知を維持し状態JSONで識別できる(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        config = {
            "feeds": [
                {"name": "Ok Feed", "url": "https://example.invalid/ok", "company": "CompA"},
                {"name": "Empty Feed", "url": "https://example.invalid/empty", "company": "CompB"},
                {"name": "Fail Feed", "url": "https://example.invalid/fail", "company": "CompC"},
            ],
            "keywords": ["testing"],
        }
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "state.json"
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("Testing Partial", "https://example.invalid/partial-ok")]),
                    _parsed_empty(),
                    _parsed_http_error(503),
                ]
            ),
        )
        ok_resp = Mock()
        ok_resp.raise_for_status.return_value = None
        post = Mock(return_value=ok_resp)
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=config,
        )
        out, err = capsys.readouterr()

        # 既定では一部失敗は exit 1 だが、成功記事は stdout / github_output / Discord へ独立配信される
        assert code == 1
        assert "https://example.invalid/partial-ok" in out
        assert gh_out.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
        # 1回目は記事通知、2回目は障害通知
        assert post.call_count == 2
        article_payload = json.loads(post.call_args_list[0].kwargs["data"])
        failure_payload = json.loads(post.call_args_list[1].kwargs["data"])
        assert article_payload["embeds"][0]["url"] == "https://example.invalid/partial-ok"
        assert "一部フィード" in failure_payload["content"]

        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_PARTIAL_FAILURE
        assert status["delivery"] == "sent"
        assert status["article_count"] == 1
        assert status["exit_code"] == 1
        assert status["feed_summary"] == {"total": 3, "succeeded": 1, "empty": 1, "failed": 1}
        assert status["failure_notification"]["decision"] == "notify_new"
        assert status["failure_notification"]["status"] == "sent"
        assert FAKE_TOKEN not in out + err + status_path.read_text(encoding="utf-8")

        # 2回目（クールダウン内 + --allow-partial-feeds）: 障害通知は抑止しつつ成功記事の独立通知は継続
        post.reset_mock()
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("Testing Partial 2", "https://example.invalid/partial-ok-2")]),
                    _parsed_empty(),
                    _parsed_http_error(503),
                ]
            ),
        )
        code2, gh_out2 = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--allow-partial-feeds",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=config,
            now=BASE_TIME + timedelta(hours=3),
            github_output=tmp_path / "github_output_2",
        )
        out2, _ = capsys.readouterr()

        assert code2 == 0
        assert "https://example.invalid/partial-ok-2" in out2
        assert gh_out2.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
        # 障害通知が抑止されるため記事通知のみ 1 回呼ばれる
        assert post.call_count == 1
        article_payload_2 = json.loads(post.call_args_list[0].kwargs["data"])
        assert article_payload_2["embeds"][0]["url"] == "https://example.invalid/partial-ok-2"

        status2 = json.loads(status_path.read_text(encoding="utf-8"))
        assert status2["collection"] == COLLECTION_PARTIAL_FAILURE
        assert status2["exit_code"] == 0
        assert status2["failure_notification"]["decision"] == "suppressed_cooldown"
        assert status2["failure_notification"]["status"] == "suppressed"
        assert status2["failure_notification"]["consecutive_occurrences"] == 2
        assert status2["failure_notification"]["notification_count"] == 1

    def test_一部失敗時にDiscord記事通知が失敗してもIssue向け標準出力とgithub_outputを維持する(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("Testing Survived", "https://example.invalid/survived")]),
                    RuntimeError(f"boom {FAKE_WEBHOOK}"),
                ]
            ),
        )
        resp = requests.Response()
        resp.status_code = 503
        post = Mock(side_effect=requests.HTTPError(FAKE_WEBHOOK, response=resp))
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--allow-partial-feeds",
            "--status-file",
            str(status_path),
            config=self.TWO_FEEDS,
        )
        out, err = capsys.readouterr()

        assert code == 0
        assert "https://example.invalid/survived" in out
        assert gh_out.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_PARTIAL_FAILURE
        assert status["delivery"] == "failed"
        assert status["failure_notification"]["status"] == "failed"
        assert FAKE_TOKEN not in out + err + status_path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("extra_args", [(), ("--allow-partial-feeds",)])
    def test_全件失敗はallow_partial_feeds指定でもfail_closedでexit1となり新着0件扱いしない(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        extra_args: tuple[str, ...],
    ):
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "state.json"
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    RuntimeError(f"auth failed Authorization: Bearer {FAKE_BEARER}"),
                    _parsed_http_error(503),
                ]
            ),
        )
        ok_resp = Mock()
        ok_resp.raise_for_status.return_value = None
        post = Mock(return_value=ok_resp)
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            *extra_args,
            config=self.TWO_FEEDS,
        )
        out, err = capsys.readouterr()

        assert code == 1
        assert out == ""
        assert not gh_out.exists()
        assert post.call_count == 1  # 記事通知ではなく障害通知のみ 1 回

        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_ALL_FAILED
        assert status["delivery"] == "not_attempted"
        assert status["article_count"] == 0
        assert status["exit_code"] == 1
        assert status["feed_summary"] == {"total": 2, "succeeded": 0, "empty": 0, "failed": 2}
        assert status["failure_notification"]["decision"] == "notify_new"
        assert status["failure_notification"]["status"] == "sent"
        assert FAKE_BEARER not in out + err + status_path.read_text(encoding="utf-8")
        assert FAKE_TOKEN not in out + err + status_path.read_text(encoding="utf-8")

    def test_同一全件失敗の再実行でクールダウン抑止と経過後の再通知と失敗時リトライが機能する(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "state.json"

        # 1回目: Discord 障害通知の送信自体が失敗 -> last_notified_at は未更新
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        fail_post = Mock(side_effect=requests.exceptions.ConnectionError(FAKE_WEBHOOK))
        monkeypatch.setattr(check_rss.requests, "post", fail_post)
        code1, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
            now=BASE_TIME,
        )
        capsys.readouterr()
        assert code1 == 1
        s1 = json.loads(status_path.read_text(encoding="utf-8"))
        assert s1["failure_notification"]["status"] == "failed"
        assert s1["failure_notification"]["notification_count"] == 0

        # 2回目（+1h）: 未通知だったため抑止せず再試行して送信成功
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        ok_resp = Mock()
        ok_resp.raise_for_status.return_value = None
        ok_post = Mock(return_value=ok_resp)
        monkeypatch.setattr(check_rss.requests, "post", ok_post)
        code2, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
            now=BASE_TIME + timedelta(hours=1),
        )
        capsys.readouterr()
        assert code2 == 1
        ok_post.assert_called_once()
        s2 = json.loads(status_path.read_text(encoding="utf-8"))
        assert s2["failure_notification"]["decision"] == "notify_retry"
        assert s2["failure_notification"]["status"] == "sent"
        assert s2["failure_notification"]["notification_count"] == 1

        # 3回目（+2h）: クールダウン内なので抑止（送信ゼロ、それでも exit 1）
        ok_post.reset_mock()
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        code3, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
            now=BASE_TIME + timedelta(hours=2),
        )
        capsys.readouterr()
        assert code3 == 1
        ok_post.assert_not_called()
        s3 = json.loads(status_path.read_text(encoding="utf-8"))
        assert s3["failure_notification"]["decision"] == "suppressed_cooldown"
        assert s3["failure_notification"]["status"] == "suppressed"
        assert s3["failure_notification"]["consecutive_occurrences"] == 3

        # 4回目（+25h）: クールダウン(24h)経過 -> 再通知
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        code4, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
            now=BASE_TIME + timedelta(hours=25),
        )
        capsys.readouterr()
        assert code4 == 1
        ok_post.assert_called_once()
        s4 = json.loads(status_path.read_text(encoding="utf-8"))
        assert s4["failure_notification"]["decision"] == "notify_cooldown_elapsed"
        assert s4["failure_notification"]["notification_count"] == 2

    def test_dry_runは通知せずステートファイルも変更しない(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "state.json"
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        post = Mock(side_effect=AssertionError("dry-runでネットワーク送信してはいけない"))
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--dry-run",
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
        )
        capsys.readouterr()

        assert code == 1
        assert not state_path.exists()
        post.assert_not_called()
        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_ALL_FAILED
        assert status["failure_notification"]["status"] == "dry_run"

    def test_破損したfailure_stateは上書きせずfail_closedで通知重複も抑止する(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        status_path = tmp_path / "status.json"
        state_path = tmp_path / "corrupt_state.json"
        original = "{corrupt"
        state_path.write_text(original, encoding="utf-8")

        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(side_effect=[_parsed_http_error(503), _parsed_http_error(503)]),
        )
        post = Mock(side_effect=AssertionError("破損ステート時は障害通知を連投しない"))
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, _ = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=self.TWO_FEEDS,
        )
        capsys.readouterr()

        assert code == 1
        assert state_path.read_text(encoding="utf-8") == original
        post.assert_not_called()
        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["failure_notification"]["decision"] == "suppressed_corrupt_state"
        assert status["failure_notification"]["status"] == "suppressed"


# ==========================================================
# 4. PR #429 QA 監査指摘の回帰テスト（P1-1〜P1-3, P2-1〜P2-3）
# ==========================================================


class TestAuditRegressions:
    """PR #429 独立 QA 監査の指摘 6 件に対する回帰テスト。"""

    def test_feedparser内部捕捉のURLErrorとHTTPExceptionはfetch_exceptionとしてリトライされる(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        url_err = feedparser.FeedParserDict(
            bozo=True,
            bozo_exception=urllib.error.URLError("connection refused"),
            entries=[],
        )
        remote_disc = feedparser.FeedParserDict(
            bozo=True,
            bozo_exception=http.client.RemoteDisconnected("closed"),
            entries=[],
        )
        status_u, reason_u, http_u, err_u, diag_u = classify_parsed_feed(url_err)
        assert status_u == FEED_STATUS_FAILED
        assert reason_u == REASON_FETCH_EXCEPTION
        assert http_u is None
        assert err_u == "URLError"
        assert diag_u == "fetch_exception: URLError"

        status_h, reason_h, _, err_h, _ = classify_parsed_feed(remote_disc)
        assert status_h == FEED_STATUS_FAILED
        assert reason_h == REASON_FETCH_EXCEPTION
        assert err_h == "RemoteDisconnected"

        config = {
            "feeds": [{"name": "Flaky Feed", "url": "https://example.invalid/flaky", "company": "Comp"}],
            "keywords": ["testing"],
        }
        sleeps: list[float] = []
        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    url_err,
                    remote_disc,
                    _parsed_succeeded([_rss_entry("QA testing recovered", "https://example.invalid/recovered")]),
                ]
            ),
        )
        feed_results: list[dict] = []
        with caplog.at_level(logging.INFO):
            articles = check_rss.check_feeds(
                config,
                set(),
                days_limit=30,
                today=BASE_TIME,
                feed_results=feed_results,
                max_retries=2,
                retry_backoff_seconds=0.5,
                sleep_fn=sleeps.append,
            )

        assert len(articles) == 1
        assert sleeps == [0.5, 1.0]
        assert feed_results[0]["status"] == FEED_STATUS_SUCCEEDED
        assert feed_results[0]["attempts"] == 3
        assert "フィード形式を確認できませんでした" not in caplog.text

    def test_feedparser内部捕捉の302リダイレクトループはhttp_errorかつ非リトライになる(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        redirect_err = feedparser.FeedParserDict(
            bozo=True,
            bozo_exception=urllib.error.HTTPError(
                "https://example.invalid/loop", 302, "Infinite loop", hdrs={}, fp=None
            ),
            entries=[],
        )
        status, reason, http_status, err_type, diag = classify_parsed_feed(redirect_err)
        assert status == FEED_STATUS_FAILED
        assert reason == REASON_HTTP_ERROR
        assert http_status == 302
        assert err_type == "HTTPError"
        assert diag == "http_error: HTTP 302"

        config = {
            "feeds": [{"name": "Loop Feed", "url": "https://example.invalid/loop", "company": "Comp"}],
            "keywords": ["testing"],
        }
        monkeypatch.setattr(check_rss.feedparser, "parse", Mock(return_value=redirect_err))
        feed_results: list[dict] = []
        with caplog.at_level(logging.WARNING):
            check_rss.check_feeds(
                config,
                set(),
                days_limit=30,
                today=BASE_TIME,
                feed_results=feed_results,
                max_retries=3,
            )

        assert feed_results[0]["status"] == FEED_STATUS_FAILED
        assert feed_results[0]["reason"] == REASON_HTTP_ERROR
        assert feed_results[0]["http_status"] == 302
        assert feed_results[0]["attempts"] == 1
        assert "HTTP 302" in caplog.text
        assert "フィード形式を確認できませんでした" not in caplog.text

    @pytest.mark.parametrize(
        "corrupt_payload",
        [
            {},
            {"schema_version": 999, "active_failure": None, "last_recovered_at": None},
            {"schema_version": "1", "active_failure": None, "last_recovered_at": None},
            {"schema_version": True, "active_failure": None, "last_recovered_at": None},
            {"schema_version": 1, "active_failure": None, "last_recovered_at": "NOT-A-DATE"},
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "fp-1",
                    "first_seen_at": "2026-12-27T08:00:00Z",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": "2026-12-27T08:00:00Z",
                    "consecutive_occurrences": "bad",
                    "notification_count": 1,
                },
                "last_recovered_at": None,
            },
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "fp-1",
                    "first_seen_at": "2026-12-27T08:00:00Z",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": "2026-12-27T08:00:00Z",
                    "consecutive_occurrences": 1,
                    "notification_count": -1,
                },
                "last_recovered_at": None,
            },
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "fp-1",
                    "first_seen_at": "2026-12-27T08:00:00Z",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": "2026-12-27T08:00:00Z",
                    "consecutive_occurrences": True,
                    "notification_count": 1,
                },
                "last_recovered_at": None,
            },
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "fp-1",
                    "first_seen_at": "2026-12-27T08:00:00Z",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": "NOT-A-DATE",
                    "consecutive_occurrences": 1,
                    "notification_count": 1,
                },
                "last_recovered_at": None,
            },
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": "fp-1",
                    "first_seen_at": "NOT-A-DATE",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": None,
                    "consecutive_occurrences": 1,
                    "notification_count": 0,
                },
                "last_recovered_at": None,
            },
        ],
    )
    def test_部分破損ステートはすべてinvalid_failure_stateとして拒否される(self, tmp_path: Path, corrupt_payload: dict):
        state_path = tmp_path / "partial_corrupt.json"
        state_path.write_text(json.dumps(corrupt_payload), encoding="utf-8")
        loaded, err = load_failure_state(state_path)
        assert loaded is None
        assert err == "invalid_failure_state"

    def test_部分破損ステート時でも一部失敗の成功記事独立配信を巻き込まずクールダウン回避もしない(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        config = {
            "feeds": [
                {"name": "Ok Feed", "url": "https://example.invalid/ok", "company": "CompA"},
                {"name": "Fail Feed", "url": "https://example.invalid/fail", "company": "CompB"},
            ],
            "keywords": ["testing"],
        }
        # 同じフィンガープリントを持つ部分破損ステート（notification_count が文字列・last_notified_at が不正）
        fp = compute_failure_fingerprint(
            COLLECTION_PARTIAL_FAILURE,
            [
                {
                    "name": "Fail Feed",
                    "url": "https://example.invalid/fail",
                    "status": FEED_STATUS_FAILED,
                    "reason": REASON_HTTP_ERROR,
                    "http_status": 503,
                    "error_type": None,
                }
            ],
        )
        state_path = tmp_path / "corrupt_fields_state.json"
        corrupt_text = json.dumps(
            {
                "schema_version": 1,
                "active_failure": {
                    "fingerprint": fp,
                    "collection": COLLECTION_PARTIAL_FAILURE,
                    "first_seen_at": "2026-12-27T08:00:00Z",
                    "last_seen_at": "2026-12-27T08:00:00Z",
                    "last_notified_at": "NOT-A-DATE",
                    "consecutive_occurrences": "bad",
                    "notification_count": [],
                },
                "last_recovered_at": None,
            }
        )
        state_path.write_text(corrupt_text, encoding="utf-8")
        status_path = tmp_path / "status.json"

        monkeypatch.setattr(
            check_rss.feedparser,
            "parse",
            Mock(
                side_effect=[
                    _parsed_succeeded([_rss_entry("Testing Survives Corrupt State", "https://example.invalid/surv")]),
                    _parsed_http_error(503),
                ]
            ),
        )
        ok_resp = Mock()
        ok_resp.raise_for_status.return_value = None
        post = Mock(return_value=ok_resp)
        monkeypatch.setattr(check_rss.requests, "post", post)

        code, gh_out = _run_main(
            monkeypatch,
            tmp_path,
            "--notify",
            "discord",
            "--allow-partial-feeds",
            "--status-file",
            str(status_path),
            "--failure-state-file",
            str(state_path),
            config=config,
        )
        out, _ = capsys.readouterr()

        # 破損ステートのため fail-closed (exit 1) だが、成功記事は stdout / github-output / Discord へ独立配信される
        assert code == 1
        assert "https://example.invalid/surv" in out
        assert gh_out.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
        # 記事通知のみ 1 回呼ばれ、障害通知はクールダウン回避せず抑止される
        assert post.call_count == 1
        sent_payload = json.loads(post.call_args_list[0].kwargs["data"])
        assert sent_payload["embeds"][0]["url"] == "https://example.invalid/surv"
        assert state_path.read_text(encoding="utf-8") == corrupt_text

        status = json.loads(status_path.read_text(encoding="utf-8"))
        assert status["collection"] == COLLECTION_PARTIAL_FAILURE
        assert status["delivery"] == "sent"
        assert status["failure_notification"]["decision"] == "suppressed_corrupt_state"
        assert status["failure_notification"]["status"] == "suppressed"

    def test_有効および壊れたシンボリックリンクを拒否し原子書込は0o600権限を設定する(self, tmp_path: Path):
        real_target = tmp_path / "target.json"
        real_target.write_text('{"schema_version": 1, "active_failure": null, "last_recovered_at": null}', "utf-8")
        valid_link = tmp_path / "valid_link.json"
        valid_link.symlink_to(real_target)

        broken_link = tmp_path / "broken_link.json"
        broken_link.symlink_to(tmp_path / "does_not_exist.json")

        for link in (valid_link, broken_link):
            loaded, err = load_failure_state(link)
            assert loaded is None
            assert err == "invalid_failure_state"
            with pytest.raises(OSError, match="symlink"):
                atomic_write_json(link, {"schema_version": 1})

        assert real_target.read_text(encoding="utf-8").startswith('{"schema_version": 1')
        assert broken_link.is_symlink()

        regular = tmp_path / "regular_state.json"
        atomic_write_json(regular, {"schema_version": 1})
        assert (regular.stat().st_mode & 0o777) == 0o600

    @pytest.mark.parametrize("scheme", ["HTTPS://", "HTTP://", "HtTpS://"])
    def test_大文字や混在スキームのBasic認証URLも伏せ字化される(self, scheme: str):
        raw_url = scheme + "alice:" + FAKE_URL_PASS + "@example.invalid/rss"
        sanitized = redact_credentials(raw_url)
        assert FAKE_URL_PASS not in sanitized
        assert "alice" not in sanitized
        assert sanitized == scheme + "REDACTED" + "@example.invalid/rss"

    @pytest.mark.parametrize("bad_backoff", ["inf", "-inf", "nan", "NaN"])
    def test_retry_backoff_secondsの非有限値はCLIとcheck_feedsの両方で拒否される(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_backoff: str
    ):
        config = {
            "feeds": [{"name": "Feed A", "url": "https://example.invalid/a", "company": "CompA"}],
            "keywords": ["testing"],
        }
        with pytest.raises(SystemExit) as exc_info:
            _run_main(
                monkeypatch,
                tmp_path,
                "--feed-retries",
                "1",
                "--retry-backoff-seconds",
                bad_backoff,
                config=config,
            )
        assert exc_info.value.code == 2

        with pytest.raises(ValueError, match="有限"):
            check_rss.check_feeds(
                config,
                set(),
                retry_backoff_seconds=float(bad_backoff),
            )
