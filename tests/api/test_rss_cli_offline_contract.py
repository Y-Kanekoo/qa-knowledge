"""外部通信を完全禁止したオフライン CLI フロー契約テスト。

実サブプロセスで `scripts/check_rss.py` を起動し、ループバック（127.0.0.1）以外の
全ネットワーク接続を `sitecustomize.py` で遮断した状態で、状態 JSON・終了コード・
サニタイズ済み診断・独立通知・障害重複抑止を検証する。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent.parent

# scan_secrets.py の誤検知を避けるため合成シークレットは結合で生成する。
SYNTHETIC_DISCORD_TOKEN = "synthetic-cli-webhook-token-not-real-012345"
SYNTHETIC_SLACK_TAIL = "T00000000/" + "B00000000/" + "SyntheticCliSlackSecret01234"
SYNTHETIC_SLACK_WEBHOOK = "https://hooks.slack.com/services/" + SYNTHETIC_SLACK_TAIL
SYNTHETIC_BEARER = "synthetic_cli_bearer_token_not_real_999"
SYNTHETIC_API_KEY = "synthetic_cli_api_key_not_real_888"
SYNTHETIC_URL_PASS = "synthetic_cli_url_pass_777"

SITECUSTOMIZE_GUARD = """\
import socket

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_ORIG_CONNECT = socket.socket.connect


def _guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOOPBACK:
            raise RuntimeError("外部ネットワークへの接続は禁止")
    return _ORIG_CONNECT(self, address)


socket.socket.connect = _guarded_connect
"""


class OfflineRssFixtureServer:
    """ループバック上で実 RSS / エラー / Discord Webhook を模擬するサーバー。"""

    def __init__(self) -> None:
        self.url: str = ""
        self.routes: dict[str, tuple[int, str, bytes, dict[str, str]]] = {}
        self.get_counts: dict[str, int] = {}
        self.webhook_requests: list[tuple[str, dict[str, Any]]] = []
        self.webhook_status: int = 204
        self.webhook_error_body: bytes = b""

    def set_route(
        self,
        path: str,
        status: int,
        content_type: str,
        body: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.routes[path] = (status, content_type, body.encode("utf-8"), dict(headers or {}))


@pytest.fixture
def offline_server() -> Iterator[OfflineRssFixtureServer]:
    fixture = OfflineRssFixtureServer()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            fixture.get_counts[path] = fixture.get_counts.get(path, 0) + 1
            status, content_type, body, extra_headers = fixture.routes.get(path, (404, "text/plain", b"not found", {}))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for header_name, header_val in extra_headers.items():
                self.send_header(header_name, header_val)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            fixture.webhook_requests.append((self.path, payload))
            body = fixture.webhook_error_body
            self.send_response(fixture.webhook_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """アクセスログを出さない。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fixture.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fixture
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _rss_xml(items: list[tuple[str, str]]) -> str:
    pub_date = datetime.now(tz=UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    entries_xml = "".join(
        f"<item><title>{title}</title><link>{link}</link><pubDate>{pub_date}</pubDate></item>" for title, link in items
    )
    return f'<rss version="2.0"><channel><title>QA Feed</title>{entries_xml}</channel></rss>'


def _atom_empty_xml() -> str:
    return '<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty Atom</title></feed>'


@pytest.fixture
def cli_workspace(tmp_path: Path) -> tuple[Path, Path]:
    """check_rss.py をサブプロセス実行する隔離ワークスペースとネットワーク遮断ガード。"""
    work = tmp_path / "repo"
    work.mkdir()
    shutil.copytree(ROOT / "scripts", work / "scripts")
    (work / "entries").mkdir()
    (work / "drafts").mkdir()

    guard_dir = tmp_path / "net_guard"
    guard_dir.mkdir()
    (guard_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_GUARD, encoding="utf-8")
    return work, guard_dir


def _run_cli(
    work: Path,
    guard_dir: Path,
    feeds_config: dict[str, Any],
    *args: str,
    webhook_url: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    (work / "feeds.yml").write_text(yaml.safe_dump(feeds_config, allow_unicode=True), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": f"{guard_dir}:{work}",
        "DISCORD_WEBHOOK_URL": webhook_url,
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "scripts/check_rss.py", *args],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_offline_cli_all_succeeded_and_all_empty_are_clearly_distinguished(
    cli_workspace: tuple[Path, Path], offline_server: OfflineRssFixtureServer
) -> None:
    work, guard_dir = cli_workspace
    offline_server.set_route(
        "/feed-ok",
        200,
        "application/rss+xml",
        _rss_xml([("QA testing automation", "https://example.invalid/article-1")]),
    )
    offline_server.set_route("/feed-empty-rss", 200, "application/rss+xml", _rss_xml([]))
    offline_server.set_route("/feed-empty-atom", 200, "application/atom+xml", _atom_empty_xml())
    webhook_url = f"{offline_server.url}/api/webhooks/123456/{SYNTHETIC_DISCORD_TOKEN}"

    # 1. 全件成功
    status_ok = work / "status_ok.json"
    gh_out_ok = work / "gh_out_ok"
    res_ok = _run_cli(
        work,
        guard_dir,
        {
            "feeds": [
                {"name": "OK Blog", "url": f"{offline_server.url}/feed-ok", "company": "CompA"},
            ],
            "keywords": ["testing"],
        },
        "--format",
        "markdown",
        "--notify",
        "discord",
        "--github-output",
        str(gh_out_ok),
        "--status-file",
        str(status_ok),
        webhook_url=webhook_url,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    assert "https://example.invalid/article-1" in res_ok.stdout
    assert gh_out_ok.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
    data_ok = json.loads(status_ok.read_text(encoding="utf-8"))
    assert data_ok["collection"] == "all_succeeded"
    assert data_ok["delivery"] == "sent"
    assert data_ok["exit_code"] == 0
    assert data_ok["feed_summary"] == {"total": 1, "succeeded": 1, "empty": 0, "failed": 0}
    assert len(offline_server.webhook_requests) == 1

    # 2. 全件空（RSS + Atom ともに有効な空フィード）
    offline_server.webhook_requests.clear()
    status_empty = work / "status_empty.json"
    gh_out_empty = work / "gh_out_empty"
    res_empty = _run_cli(
        work,
        guard_dir,
        {
            "feeds": [
                {"name": "Empty RSS", "url": f"{offline_server.url}/feed-empty-rss", "company": "CompB"},
                {"name": "Empty Atom", "url": f"{offline_server.url}/feed-empty-atom", "company": "CompC"},
            ],
            "keywords": ["testing"],
        },
        "--format",
        "markdown",
        "--notify",
        "discord",
        "--github-output",
        str(gh_out_empty),
        "--status-file",
        str(status_empty),
        webhook_url=webhook_url,
    )
    assert res_empty.returncode == 0, res_empty.stderr
    assert res_empty.stdout == ""
    assert gh_out_empty.read_text(encoding="utf-8") == "article_count=0\nhas_new_articles=false\n"
    data_empty = json.loads(status_empty.read_text(encoding="utf-8"))
    assert data_empty["collection"] == "all_empty"
    assert data_empty["delivery"] == "no_articles"
    assert data_empty["exit_code"] == 0
    assert data_empty["feed_summary"] == {"total": 2, "succeeded": 0, "empty": 2, "failed": 0}
    assert offline_server.webhook_requests == []


def test_offline_cli_partial_failure_keeps_independent_delivery_and_dedups_alerts(
    cli_workspace: tuple[Path, Path], offline_server: OfflineRssFixtureServer
) -> None:
    work, guard_dir = cli_workspace
    offline_server.set_route(
        "/feed-ok",
        200,
        "application/rss+xml",
        _rss_xml([("QA testing partial", "https://example.invalid/partial-1")]),
    )
    offline_server.set_route("/feed-empty", 200, "application/rss+xml", _rss_xml([]))
    offline_server.set_route(
        "/feed-503",
        503,
        "text/plain",
        f"Authorization: Bearer {SYNTHETIC_BEARER}\n{SYNTHETIC_SLACK_WEBHOOK}",
    )
    webhook_url = f"{offline_server.url}/api/webhooks/123456/{SYNTHETIC_DISCORD_TOKEN}"
    state_file = work / "failure_state.json"
    status_file_1 = work / "status_partial_1.json"
    gh_out_1 = work / "gh_out_1"

    port = offline_server.url.rsplit(":", 1)[1]
    fail_feed_url = (
        "http://" + "qauser:" + SYNTHETIC_URL_PASS + f"@127.0.0.1:{port}/feed-503?api_key={SYNTHETIC_API_KEY}"
    )
    feeds_config = {
        "feeds": [
            {"name": "OK Feed", "url": f"{offline_server.url}/feed-ok", "company": "CompA"},
            {"name": "Empty Feed", "url": f"{offline_server.url}/feed-empty", "company": "CompB"},
            {"name": "Fail Feed", "url": fail_feed_url, "company": "CompC"},
        ],
        "keywords": ["testing"],
    }

    # 1回目（既定: --allow-partial-feeds なし）-> exit 1 だが成功記事の独立通知は継続
    res1 = _run_cli(
        work,
        guard_dir,
        feeds_config,
        "--format",
        "markdown",
        "--notify",
        "discord",
        "--github-output",
        str(gh_out_1),
        "--status-file",
        str(status_file_1),
        "--failure-state-file",
        str(state_file),
        "--failure-cooldown-hours",
        "24",
        webhook_url=webhook_url,
    )
    assert res1.returncode == 1
    assert "https://example.invalid/partial-1" in res1.stdout
    assert gh_out_1.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
    # 記事通知 + 障害通知の2回
    assert len(offline_server.webhook_requests) == 2

    status1 = json.loads(status_file_1.read_text(encoding="utf-8"))
    assert status1["collection"] == "partial_failure"
    assert status1["delivery"] == "sent"
    assert status1["article_count"] == 1
    assert status1["exit_code"] == 1
    assert status1["feed_summary"] == {"total": 3, "succeeded": 1, "empty": 1, "failed": 1}
    assert status1["failure_notification"]["decision"] == "notify_new"
    assert status1["failure_notification"]["status"] == "sent"
    run1_payloads = [payload for _, payload in offline_server.webhook_requests]

    # 2回目（クールダウン内 + --allow-partial-feeds）-> 障害通知は重複抑止、記事通知のみ継続、exit 0
    offline_server.webhook_requests.clear()
    status_file_2 = work / "status_partial_2.json"
    gh_out_2 = work / "gh_out_2"
    res2 = _run_cli(
        work,
        guard_dir,
        feeds_config,
        "--format",
        "markdown",
        "--notify",
        "discord",
        "--allow-partial-feeds",
        "--github-output",
        str(gh_out_2),
        "--status-file",
        str(status_file_2),
        "--failure-state-file",
        str(state_file),
        "--failure-cooldown-hours",
        "24",
        webhook_url=webhook_url,
    )
    assert res2.returncode == 0
    assert "https://example.invalid/partial-1" in res2.stdout
    assert gh_out_2.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
    # 障害通知が抑止され、記事通知のみ 1 回送信
    assert len(offline_server.webhook_requests) == 1
    assert "新着QA関連記事" in offline_server.webhook_requests[0][1]["content"]
    run2_payloads = [payload for _, payload in offline_server.webhook_requests]

    status2 = json.loads(status_file_2.read_text(encoding="utf-8"))
    assert status2["collection"] == "partial_failure"
    assert status2["exit_code"] == 0
    assert status2["failure_notification"]["decision"] == "suppressed_cooldown"
    assert status2["failure_notification"]["status"] == "suppressed"
    assert status2["failure_notification"]["consecutive_occurrences"] == 2
    assert status2["failure_notification"]["notification_count"] == 1

    # 全出力（stdout / stderr / status JSON / state JSON / Discord送信ペイロード）に秘密情報が漏れていないこと
    all_artifacts = "\n".join(
        [
            res1.stdout,
            res1.stderr,
            res2.stdout,
            res2.stderr,
            status_file_1.read_text(encoding="utf-8"),
            status_file_2.read_text(encoding="utf-8"),
            state_file.read_text(encoding="utf-8"),
            json.dumps(run1_payloads + run2_payloads, ensure_ascii=False),
        ]
    )
    for secret in (
        SYNTHETIC_DISCORD_TOKEN,
        SYNTHETIC_SLACK_TAIL,
        SYNTHETIC_BEARER,
        SYNTHETIC_API_KEY,
        SYNTHETIC_URL_PASS,
    ):
        assert secret not in all_artifacts


def test_offline_cli_all_failed_blocks_external_network_and_fails_closed(
    cli_workspace: tuple[Path, Path], offline_server: OfflineRssFixtureServer
) -> None:
    work, guard_dir = cli_workspace
    offline_server.set_route(
        "/feed-html",
        200,
        "text/html",
        f"<html><body>X-API-Key: {SYNTHETIC_API_KEY} {SYNTHETIC_SLACK_WEBHOOK}</body></html>",
    )
    webhook_url = f"{offline_server.url}/api/webhooks/123456/{SYNTHETIC_DISCORD_TOKEN}"
    state_file = work / "all_failed_state.json"
    status_file_1 = work / "status_all_failed_1.json"
    gh_out_1 = work / "gh_out_all_failed_1"

    feeds_config = {
        "feeds": [
            # 外部ネットワーク（RFC 5737 TEST-NET-1）はオフラインガードで即遮断される
            {"name": "Blocked External", "url": "http://192.0.2.1/feed.xml", "company": "External"},
            {"name": "HTML Error Feed", "url": f"{offline_server.url}/feed-html", "company": "Broken"},
        ],
        "keywords": ["testing"],
    }

    # --allow-partial-feeds を付けても全件失敗は必ず exit 1（fail-closed）
    res1 = _run_cli(
        work,
        guard_dir,
        feeds_config,
        "--format",
        "json",
        "--allow-partial-feeds",
        "--notify",
        "discord",
        "--github-output",
        str(gh_out_1),
        "--status-file",
        str(status_file_1),
        "--failure-state-file",
        str(state_file),
        "--failure-cooldown-hours",
        "24",
        webhook_url=webhook_url,
        extra_env={"SLACK_WEBHOOK_URL": SYNTHETIC_SLACK_WEBHOOK},
    )
    assert res1.returncode == 1
    assert res1.stdout == ""
    assert not gh_out_1.exists()
    assert len(offline_server.webhook_requests) == 1
    assert "全フィード" in offline_server.webhook_requests[0][1]["content"]

    status1 = json.loads(status_file_1.read_text(encoding="utf-8"))
    assert status1["collection"] == "all_failed"
    assert status1["delivery"] == "not_attempted"
    assert status1["article_count"] == 0
    assert status1["exit_code"] == 1
    assert status1["feed_summary"] == {"total": 2, "succeeded": 0, "empty": 0, "failed": 2}
    assert {f["reason"] for f in status1["feeds"]} == {"fetch_exception", "invalid_feed"}
    assert status1["failure_notification"]["decision"] == "notify_new"
    assert status1["failure_notification"]["status"] == "sent"

    # 同一全件失敗の連続実行 -> 障害通知はクールダウン抑止、それでも exit 1 を維持
    offline_server.webhook_requests.clear()
    status_file_2 = work / "status_all_failed_2.json"
    res2 = _run_cli(
        work,
        guard_dir,
        feeds_config,
        "--format",
        "json",
        "--allow-partial-feeds",
        "--notify",
        "discord",
        "--status-file",
        str(status_file_2),
        "--failure-state-file",
        str(state_file),
        "--failure-cooldown-hours",
        "24",
        webhook_url=webhook_url,
    )
    assert res2.returncode == 1
    assert res2.stdout == ""
    assert offline_server.webhook_requests == []

    status2 = json.loads(status_file_2.read_text(encoding="utf-8"))
    assert status2["collection"] == "all_failed"
    assert status2["exit_code"] == 1
    assert status2["failure_notification"]["decision"] == "suppressed_cooldown"
    assert status2["failure_notification"]["status"] == "suppressed"
    assert status2["failure_notification"]["consecutive_occurrences"] == 2

    combined = "\n".join(
        [
            res1.stdout,
            res1.stderr,
            res2.stdout,
            res2.stderr,
            status_file_1.read_text(encoding="utf-8"),
            status_file_2.read_text(encoding="utf-8"),
            state_file.read_text(encoding="utf-8"),
        ]
    )
    for secret in (SYNTHETIC_DISCORD_TOKEN, SYNTHETIC_SLACK_TAIL, SYNTHETIC_API_KEY):
        assert secret not in combined


def test_offline_cli_retries_real_urlerror_and_does_not_retry_302_redirect_loop(
    cli_workspace: tuple[Path, Path], offline_server: OfflineRssFixtureServer
) -> None:
    work, guard_dir = cli_workspace
    offline_server.set_route(
        "/feed-loop",
        302,
        "text/plain",
        "redirect",
        headers={"Location": "/feed-loop"},
    )
    # 閉じたローカルポートを割り当て、実 feedparser の URLError 経路を完全オフラインで踏む
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    status_file = work / "status_retry.json"
    state_file = work / "state_retry.json"
    res = _run_cli(
        work,
        guard_dir,
        {
            "feeds": [
                {"name": "Closed Port Feed", "url": f"http://127.0.0.1:{closed_port}/feed.xml", "company": "Closed"},
                {"name": "Redirect Loop Feed", "url": f"{offline_server.url}/feed-loop", "company": "Loop"},
            ],
            "keywords": ["testing"],
        },
        "--feed-retries",
        "2",
        "--retry-backoff-seconds",
        "0",
        "--status-file",
        str(status_file),
        "--failure-state-file",
        str(state_file),
    )

    assert res.returncode == 1
    assert (status_file.stat().st_mode & 0o777) == 0o600
    assert (state_file.stat().st_mode & 0o777) == 0o600

    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["collection"] == "all_failed"
    by_name = {item["name"]: item for item in status["feeds"]}

    assert by_name["Closed Port Feed"]["reason"] == "fetch_exception"
    assert by_name["Closed Port Feed"]["error_type"] == "URLError"
    assert by_name["Closed Port Feed"]["attempts"] == 3

    assert by_name["Redirect Loop Feed"]["reason"] == "http_error"
    assert by_name["Redirect Loop Feed"]["http_status"] == 302
    assert by_name["Redirect Loop Feed"]["attempts"] == 1
    assert "フィード形式を確認できませんでした" not in res.stderr


def test_offline_cli_rejects_symlinks_partial_corrupt_state_and_nonfinite_backoff(
    cli_workspace: tuple[Path, Path], offline_server: OfflineRssFixtureServer
) -> None:
    work, guard_dir = cli_workspace
    offline_server.set_route(
        "/feed-ok",
        200,
        "application/rss+xml",
        _rss_xml([("QA testing symlink safe", "https://example.invalid/symlink-safe")]),
    )
    offline_server.set_route("/feed-503", 503, "text/plain", "unavailable")
    upper_url = "HTTPS://" + "alice:" + SYNTHETIC_URL_PASS + "@example.invalid/feed"
    feeds_config = {
        "feeds": [
            {"name": "OK Feed", "url": f"{offline_server.url}/feed-ok", "company": "CompA"},
            {"name": f"Fail Feed ({upper_url})", "url": f"{offline_server.url}/feed-503", "company": "CompB"},
        ],
        "keywords": ["testing"],
    }

    # 1. --retry-backoff-seconds inf / nan は即座に CLI エラー (exit 2)
    for bad_val in ("inf", "nan"):
        bad_res = _run_cli(
            work,
            guard_dir,
            feeds_config,
            "--feed-retries",
            "1",
            "--retry-backoff-seconds",
            bad_val,
        )
        assert bad_res.returncode == 2

    # 2. 壊れた symlink の --failure-state-file は fail-closed かつ独立記事配信を維持し、大文字スキーム認証も伏せ字化
    broken_state_link = work / "broken_state.json"
    broken_state_link.symlink_to(work / "nonexistent_target.json")
    status_file = work / "status_symlink.json"
    gh_out = work / "gh_out_symlink"
    res_sym = _run_cli(
        work,
        guard_dir,
        feeds_config,
        "--format",
        "markdown",
        "--allow-partial-feeds",
        "--github-output",
        str(gh_out),
        "--status-file",
        str(status_file),
        "--failure-state-file",
        str(broken_state_link),
    )
    assert res_sym.returncode == 1
    assert "https://example.invalid/symlink-safe" in res_sym.stdout
    assert gh_out.read_text(encoding="utf-8") == "article_count=1\nhas_new_articles=true\n"
    assert broken_state_link.is_symlink()
    assert not (work / "nonexistent_target.json").exists()
    assert (status_file.stat().st_mode & 0o777) == 0o600

    status_data = json.loads(status_file.read_text(encoding="utf-8"))
    assert status_data["failure_notification"]["decision"] == "suppressed_corrupt_state"
    assert SYNTHETIC_URL_PASS not in res_sym.stdout + res_sym.stderr + status_file.read_text(encoding="utf-8")

    # 3. --status-file に有効 symlink を渡した場合は書き込まず fail-closed (exit 1)
    real_status_target = work / "real_status_target.json"
    real_status_target.write_text('{"keep": true}\n', encoding="utf-8")
    status_link = work / "status_link.json"
    status_link.symlink_to(real_status_target)
    res_status_sym = _run_cli(
        work,
        guard_dir,
        {
            "feeds": [{"name": "OK Feed", "url": f"{offline_server.url}/feed-ok", "company": "CompA"}],
            "keywords": ["testing"],
        },
        "--status-file",
        str(status_link),
    )
    assert res_status_sym.returncode == 1
    assert real_status_target.read_text(encoding="utf-8") == '{"keep": true}\n'
    assert status_link.is_symlink()
