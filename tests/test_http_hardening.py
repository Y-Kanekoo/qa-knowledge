"""通信の防御（SSRF・TLS・制限時間・容量制限・展開）を、ローカルの実サーバーで検証する。"""

from __future__ import annotations

import ast
import base64
import gzip
import http.client
import os
import socket
import ssl
import subprocess
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import feedparser
import pytest
import requests

from scripts import _http, check_links, check_rss, scaffold
from scripts._http import (
    BlockedDestinationError,
    DeadlineExceededError,
    ResponseDecodeError,
    ResponseTooLargeError,
    build_safe_feed_handlers,
    create_pinned_connection,
    create_session,
    deadline_scope,
    decompress_chunks_limited,
    is_allowed_ip,
    parse_feed_bytes,
    read_limited_bytes,
    request_following_redirects,
    resolve_and_validate_host,
)

ROOT = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024
METADATA_URL = "http://169.254.169.254/latest/meta-data/"
RSS = (
    b'<rss version="2.0"><channel><title>QA</title>'
    b"<item><title>QA testing</title><link>https://example.com/a</link></item></channel></rss>"
)


class RouteServer:
    """パスごとに応答処理を登録する偽サーバー。受けたリクエストと送信量を記録する。"""

    def __init__(self, tls_context: ssl.SSLContext | None = None) -> None:
        self.routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.sent_bytes = 0
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _reply(self) -> None:
                self.close_connection = True
                fixture.requests.append((self.command, self.path, dict(self.headers)))
                try:
                    fixture.routes[self.path](self)
                except OSError:
                    pass  # 防御側が途中で切断した

            do_GET = do_HEAD = _reply

            def log_message(self, format: str, *args: object) -> None:
                """アクセスログを出さない。"""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls_context is not None:
            self._server.socket = tls_context.wrap_socket(self._server.socket, server_side=True)
            self._server.handle_error = lambda *args: None  # クライアントが拒否した TLS は正常系
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reply(
        self, path: str, status: int = 200, body: bytes = b"", headers: dict[str, str] | None = None, **options: int
    ) -> str:
        """固定の応答を登録する。content_length を渡すと、実際と異なる長さを宣言する。"""

        def send(handler: BaseHTTPRequestHandler) -> None:
            handler.send_response(status)
            for name, value in (headers or {}).items():
                handler.send_header(name, value)
            handler.send_header("Content-Length", str(options.get("content_length", len(body))))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)

        self.routes[path] = send
        return self.url + path

    def huge(self, path: str, status: int, headers: dict[str, str] | None = None) -> str:
        """200MiB の本文を、相手が切断するまで送り続ける応答を登録する。"""

        def send(handler: BaseHTTPRequestHandler) -> None:
            handler.send_response(status)
            for name, value in (headers or {}).items():
                handler.send_header(name, value)
            handler.send_header("Content-Length", str(200 * MIB))
            handler.end_headers()
            for _ in range(200):
                handler.wfile.write(b"x" * MIB)
                self.sent_bytes += MIB

        self.routes[path] = send
        return self.url + path

    def drip(self, path: str, prefix: bytes, *, seconds: float = 4.0) -> str:
        """prefix の後、0.05秒ごとに1バイトずつ送る応答を登録する。"""

        def send(handler: BaseHTTPRequestHandler) -> None:
            handler.wfile.write(prefix)
            for _ in range(int(seconds / 0.05)):
                handler.wfile.write(b"a")
                time.sleep(0.05)

        self.routes[path] = send
        return self.url + path


@pytest.fixture
def server() -> Iterator[RouteServer]:
    instance = RouteServer()
    yield instance
    instance.close()


@pytest.fixture
def other_server() -> Iterator[RouteServer]:
    instance = RouteServer()
    yield instance
    instance.close()


def fetch_feed(url: str, *, retries: int = 0) -> tuple[list[dict], dict]:
    """check_feeds() を通して1フィードを取得し、記事と状態を返す。"""
    config = {"feeds": [{"name": "Feed", "company": "Example", "url": url}], "keywords": ["testing"]}
    results: list[dict] = []
    articles = check_rss.check_feeds(config, set(), days_limit=0, feed_results=results, max_retries=retries)
    return articles, results[0]


def get(url: str, *, seconds: float = 5.0, session: requests.Session | None = None) -> requests.Response:
    return request_following_redirects(
        (session or create_session(retries=0)).get, url, headers={}, timeout=5, deadline=time.monotonic() + seconds
    )


def resolve_to(monkeypatch: pytest.MonkeyPatch, *ips: str) -> list[str]:
    """どのホスト名も ips へ解決されるようにし、問い合わせたホスト名の記録を返す。"""
    calls: list[str] = []

    def fake(host: str, port: int, *args: object, **kwargs: object) -> list[tuple]:
        calls.append(host)
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0))
            if ":" in ip
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return calls


# ---------- SSRF（P1-7 / S5 / S9） ----------

DISALLOWED_IPS = [
    "0.0.0.0",
    "10.0.0.1",
    "100.64.0.1",
    "100.100.100.200",
    "168.63.129.16",
    "169.254.169.254",
    "172.16.0.1",
    "192.168.0.1",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
    "::",
    "::ffff:169.254.169.254",
    "::ffff:10.0.0.1",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b:1::1",
    "2001::1",
    "2002:a9fe:a9fe::1",
    "fc00::1",
    "fd00:ec2::254",
    "fe80::1",
    "fe80::1%en0",
    "2606:4700::1111%en0",
    "fec0::1",
    "feff::1",
    "ff02::1",
    "not-an-ip",
    "",
]


@pytest.mark.parametrize("ip", DISALLOWED_IPS)
def test_内部アドレスはループバック許可時も拒否する(ip: str):
    assert is_allowed_ip(ip) is False
    assert is_allowed_ip(ip, allow_loopback=True) is False


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "::ffff:8.8.8.8", "2606:4700:4700::1111"])
def test_公開アドレスは許可する(ip: str):
    assert is_allowed_ip(ip, allow_loopback=False) is True


@pytest.mark.parametrize("ip", ["127.0.0.1", "127.8.8.8", "::1", "::ffff:127.0.0.1"])
def test_ループバックは環境変数を設定したときだけ許可する(ip: str, monkeypatch: pytest.MonkeyPatch):
    assert is_allowed_ip(ip) is True  # conftest.py が設定している
    for value in ("0", "true", ""):
        monkeypatch.setenv("QA_KNOWLEDGE_ALLOW_LOOPBACK", value)
        assert is_allowed_ip(ip) is False
    monkeypatch.delenv("QA_KNOWLEDGE_ALLOW_LOOPBACK")
    assert is_allowed_ip(ip) is False


@pytest.mark.parametrize(
    "host",
    [
        "169.254.169.254",
        "2852039166",
        "0xa9fea9fe",
        "0251.0376.43518",
        "169.254.43518",
        "0xa9.254.169.254",
        "0",
        "10.1",
        "[::ffff:169.254.169.254]",
        "[fec0::1]",
    ],
)
def test_難読化したIP表記は接続前に拒否する(host: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("接続を試みた"))
    with pytest.raises(BlockedDestinationError) as error:
        create_pinned_connection((host, 80), 1)
    assert isinstance(error.value, OSError)
    assert isinstance(error.value, requests.exceptions.RequestException)


def test_公開IPと内部IPが混在する応答は全体を拒否する(monkeypatch: pytest.MonkeyPatch):
    resolve_to(monkeypatch, "8.8.8.8", "10.0.0.1")
    with pytest.raises(BlockedDestinationError):
        resolve_and_validate_host("mixed.example.com", 443)


def test_名前解決は1回だけ行い検証したIPへ接続する(server: RouteServer, monkeypatch: pytest.MonkeyPatch):
    """2回目の問い合わせで内部IPを返すDNSリバインディングが成立しないことを確かめる。"""
    server.reply("/feed", body=RSS)
    calls = resolve_to(monkeypatch, "127.0.0.1")
    articles, _ = fetch_feed(f"http://rebind.example.com:{server.port}/feed")
    assert [article["url"] for article in articles] == ["https://example.com/a"]
    assert calls == ["rebind.example.com"]

    calls.clear()
    with get(f"http://rebind.example.com:{server.port}/feed") as response:
        assert response.status_code == 200
    assert calls == ["rebind.example.com"]
    assert {headers["Host"] for _, _, headers in server.requests} == {f"rebind.example.com:{server.port}"}


def test_IPv6で接続できなければ次のIPv4を試す(server: RouteServer, monkeypatch: pytest.MonkeyPatch):
    resolve_to(monkeypatch, "::1", "127.0.0.1")
    attempts: list[str] = []
    original = socket.socket.connect

    def record(self: socket.socket, address: tuple) -> None:
        attempts.append(address[0])
        original(self, address)

    monkeypatch.setattr(socket.socket, "connect", record)
    create_pinned_connection(("dual.example.com", server.port), 2).close()
    assert attempts == ["::1", "127.0.0.1"]


def test_既定の設定ではループバックのフィードもリンクも取得しない(server: RouteServer, monkeypatch: pytest.MonkeyPatch):
    url = server.reply("/feed", body=RSS)
    monkeypatch.delenv("QA_KNOWLEDGE_ALLOW_LOOPBACK")
    articles, result = fetch_feed(url)
    assert articles == []
    assert (result["status"], result["reason"], result["error_type"]) == ("failed", "fetch_exception", "URLError")
    checked = check_links.check_url({"filename": "a.md", "url": url})
    assert (checked["success"], checked["status"]) == (False, "リクエストエラー: BlockedDestinationError")
    with pytest.raises(SystemExit):
        scaffold.fetch_html(url)
    assert server.requests == []


@pytest.mark.parametrize("target", [METADATA_URL, "http://[fec0::1]/", "http://2852039166/"])
def test_内部アドレスへのリダイレクトは3経路すべてで拒否する(server: RouteServer, target: str):
    url = server.reply("/redirect", 302, headers={"Location": target})
    assert fetch_feed(url)[1]["reason"] == "fetch_exception"
    checked = check_links.check_url({"filename": "a.md", "url": url})
    assert checked["status"] == "リクエストエラー: BlockedDestinationError"
    with pytest.raises(BlockedDestinationError):
        get(url)
    with pytest.raises(SystemExit):
        scaffold.fetch_html(url)


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://example.com/x", "data:text/plain,x"])
def test_httpとhttps以外のリダイレクト先は拒否する(server: RouteServer, target: str):
    url = server.reply("/redirect", 302, headers={"Location": target})
    articles, result = fetch_feed(url)
    assert articles == []
    assert result["status"] == "failed"
    with pytest.raises(requests.exceptions.RequestException):
        get(url)


@pytest.mark.parametrize("authority", ["user:{}@127.0.0.1", "user@127.0.0.1", "127%2E0.0.1"])
def test_IPとしては許可される宛先でも不正なURLへのリダイレクトは拒否する(
    server: RouteServer, other_server: RouteServer, authority: str
):
    """IP の検証だけでは通る宛先を使い、転送先の URL 自体も検証していることを確かめる。"""
    other_server.reply("/feed", body=RSS)
    target = f"http://{authority.format('synthetic' + '-pass')}:{other_server.port}/feed"
    url = server.reply("/redirect", 302, headers={"Location": target})
    articles, result = fetch_feed(url)
    assert articles == []
    assert (result["status"], result["reason"]) == ("failed", "fetch_exception")
    if "@" in authority:  # requests は %2E を復号してから検証・接続するため、表記の食い違いが起きない
        with pytest.raises(BlockedDestinationError):
            get(url)
    assert other_server.requests == []


def test_SSRFの拒否は再試行しない(monkeypatch: pytest.MonkeyPatch):
    calls = resolve_to(monkeypatch, "10.0.0.1")
    with pytest.raises(BlockedDestinationError):
        get("http://internal.example.com/", session=create_session(retries=3))
    assert len(calls) == 1


def test_環境変数のプロキシを使わない(server: RouteServer, monkeypatch: pytest.MonkeyPatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    url = server.reply("/feed", body=RSS)
    assert len(fetch_feed(url)[0]) == 1
    with get(url) as response:
        assert response.status_code == 200


# ---------- TLS（S9） ----------


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """good.example.com だけに有効な自己署名証明書をその場で作る。"""
    directory = tmp_path_factory.mktemp("tls")
    config, cert, key = directory / "openssl.cnf", directory / "cert.pem", directory / "key.pem"
    config.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=good.example.com\n"
        "[ext]\nsubjectAltName=DNS:good.example.com\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,digitalSignature,keyCertSign\nsubjectKeyIdentifier=hash\n"
    )
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-config", str(config)]
    subprocess.run([*command, "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


@pytest.fixture
def tls_server(certificate: tuple[Path, Path]) -> Iterator[tuple[RouteServer, list[str | None]]]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    server_names: list[str | None] = []
    context.sni_callback = lambda sock, name, ctx: server_names.append(name)
    instance = RouteServer(context)
    instance.reply("/feed", body=RSS)
    yield instance, server_names
    instance.close()


def test_TLSは元のホスト名でSNIを送り証明書を検証する(
    tls_server: tuple[RouteServer, list[str | None]],
    certificate: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    server, server_names = tls_server
    monkeypatch.setattr(_http.certifi, "where", lambda: str(certificate[0]))
    resolve_to(monkeypatch, "127.0.0.1")
    session = create_session(retries=0)
    session.verify = str(certificate[0])

    good = f"https://good.example.com:{server.port}/feed"
    assert len(fetch_feed(good)[0]) == 1
    with get(good, session=session) as response:
        assert read_limited_bytes(response) == RSS
    assert server_names == ["good.example.com", "good.example.com"]

    # 同じ証明書を信頼していても、ホスト名が一致しなければ接続しない
    accepted = len(server.requests)
    wrong = f"https://wrong.example.com:{server.port}/feed"
    articles, result = fetch_feed(wrong)
    assert articles == []
    assert result["reason"] == "fetch_exception"
    with pytest.raises(requests.exceptions.SSLError):
        get(wrong, session=session)
    assert len(server.requests) == accepted


def test_信頼していない証明書を拒否する(
    tls_server: tuple[RouteServer, list[str | None]], monkeypatch: pytest.MonkeyPatch
):
    server, _ = tls_server
    resolve_to(monkeypatch, "127.0.0.1")
    url = f"https://good.example.com:{server.port}/feed"
    assert fetch_feed(url)[1]["reason"] == "fetch_exception"
    with pytest.raises(requests.exceptions.SSLError):
        get(url)
    assert server.requests == []


# ---------- 欠けた本文（S1） ----------


def test_ContentLengthに満たないフィードを成功扱いにしない(server: RouteServer):
    url = server.reply("/feed", body=RSS, content_length=len(RSS) + 100)
    articles, result = fetch_feed(url)
    assert articles == []
    assert (result["status"], result["reason"]) == ("failed", "fetch_exception")
    assert result["error_type"] == "IncompleteRead"


def test_途中で切れたchunked応答を成功扱いにしない(server: RouteServer):
    def send(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        handler.wfile.write(f"{len(RSS):x}\r\n".encode() + RSS + b"\r\n")  # 終端のチャンクを送らない

    server.routes["/feed"] = send
    _, result = fetch_feed(server.url + "/feed")
    assert (result["reason"], result["error_type"]) == ("fetch_exception", "IncompleteRead")
    with get(server.url + "/feed") as response, pytest.raises(requests.exceptions.ChunkedEncodingError):
        read_limited_bytes(response)


def test_骨格生成もContentLengthに満たない本文を拒否する(server: RouteServer):
    url = server.reply("/page", body=b"<title>x</title>", content_length=100)
    with get(url) as response, pytest.raises(requests.exceptions.RequestException):
        read_limited_bytes(response)
    with pytest.raises(SystemExit):
        scaffold.fetch_html(url)


# ---------- リダイレクト（S3 / S8） ----------


def test_リダイレクト応答の巨大な本文を読まない(server: RouteServer):
    final = server.reply("/final", body=RSS)
    url = server.huge("/redirect", 302, {"Location": final})
    for fetch in (lambda: fetch_feed(url)[0], lambda: get(url).close(), lambda: scaffold.fetch_html(url)):
        server.sent_bytes = 0
        started = time.monotonic()
        fetch()
        assert time.monotonic() - started < 3
        assert server.sent_bytes <= 20 * MIB  # OS の送受信バッファーに入る分だけ


def test_再試行する503応答の巨大な本文を読まない(server: RouteServer):
    url = server.huge("/busy", 503)
    with pytest.raises(requests.exceptions.RetryError):
        get(url, session=create_session(retries=1))
    assert len(server.requests) == 2
    assert server.sent_bytes <= 40 * MIB


def test_リンク確認は405後のGETで本文を読まない(server: RouteServer):
    def send(handler: BaseHTTPRequestHandler) -> None:
        if handler.command == "HEAD":
            handler.send_response(405)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            huge(handler)

    url = server.huge("/page", 200)
    huge = server.routes["/page"]
    server.routes["/page"] = send
    result = check_links.check_url({"filename": "a.md", "url": url})
    assert (result["success"], result["status"]) == (True, "200 OK")
    assert [method for method, _, _ in server.requests] == ["HEAD", "GET"]
    assert server.sent_bytes <= 20 * MIB


def test_相対リダイレクトと日本語のリダイレクト先を辿る(server: RouteServer):
    server.reply("/%E8%A8%98%E4%BA%8B", body=RSS)
    url = server.reply("/a", 301, headers={"Location": "/記事".encode().decode("latin-1")})
    with get(url) as response:
        assert response.status_code == 200
    assert len(fetch_feed(url)[0]) == 1


def test_リダイレクトは5回まで(server: RouteServer):
    for index in range(6):
        server.reply(f"/{index}", 302, headers={"Location": f"/{index + 1}"})
    server.reply("/6", body=b"ok")
    with get(server.url + "/1") as response:
        assert response.status_code == 200
    with pytest.raises(requests.exceptions.TooManyRedirects):
        get(server.url + "/0")


@pytest.mark.parametrize("body", [b"", b"not gzip"])
def test_リダイレクト応答は圧縮指定があっても展開しない(server: RouteServer, body: bytes):
    server.reply("/final", body=RSS)
    url = server.reply("/a", 302, body, {"Location": "/final", "Content-Encoding": "gzip"})
    assert len(fetch_feed(url)[0]) == 1
    with get(url) as response:
        assert response.status_code == 200


def test_Locationのない302の本文をフィードとして扱わない(server: RouteServer):
    articles, result = fetch_feed(server.reply("/a", 302, RSS))
    assert articles == []
    assert result["status"] == "failed"


def test_別オリジンへのリダイレクトでは認証情報を送らない(server: RouteServer, other_server: RouteServer):
    other_server.reply("/final", body=RSS)
    server.reply("/cross", 302, headers={"Location": other_server.url + "/final"})
    server.reply("/same", 302, headers={"Location": "/final"})
    server.reply("/final", body=RSS)
    # secret-scan の誤検知を避けるため、認証情報つきURLは結合して作る
    base = f"http://user:{'synthetic' + '-pass'}@127.0.0.1:{server.port}"
    expected = "Basic " + base64.b64encode(b"user:synthetic-pass").decode()

    assert len(fetch_feed(base + "/cross")[0]) == 1
    assert server.requests[0][2]["Authorization"] == expected
    assert "Authorization" not in other_server.requests[0][2]

    server.requests.clear()
    assert len(fetch_feed(base + "/same")[0]) == 1
    assert [headers.get("Authorization") for _, _, headers in server.requests] == [expected, expected]


# ---------- 制限時間（S4 / S7 / P1-4 / P2-8） ----------


@pytest.fixture
def short_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    original = build_safe_feed_handlers
    monkeypatch.setattr(check_rss, "build_safe_feed_handlers", lambda: original(total_timeout=0.4))
    monkeypatch.setattr(check_links, "TOTAL_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(scaffold, "TOTAL_TIMEOUT_SECONDS", 0.4)


@pytest.mark.parametrize(
    "prefix",
    [
        b"",
        b"HTTP/1.1 200 OK\r\nX-Slow: ",
        b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n<rss>",
        b"HTTP/1.1 200 OK\r\n\r\n<rss>",
    ],
    ids=["ステータス行", "ヘッダー", "本文", "長さ不明の本文"],
)
def test_1バイトずつ送る相手を全体の制限時間で打ち切る(server: RouteServer, short_deadlines: None, prefix: bytes):
    url = server.drip("/slow", prefix)

    started = time.monotonic()
    _, result = fetch_feed(url)
    assert time.monotonic() - started < 1.5
    assert (result["status"], result["reason"]) == ("failed", "fetch_exception")

    started = time.monotonic()
    with pytest.raises(SystemExit):
        scaffold.fetch_html(url)
    assert time.monotonic() - started < 1.5


def test_リンク確認は再試行を含む合計時間で打ち切る(server: RouteServer, short_deadlines: None):
    url = server.drip("/slow", b"HTTP/1.1 200 OK\r\nX-Slow: ")
    started = time.monotonic()
    result = check_links.check_url({"filename": "a.md", "url": url})
    assert time.monotonic() - started < 1.5
    assert (result["success"], result["status"]) == (False, "タイムアウト（全体0.4秒）")


def test_制限時間はリダイレクト全体で共有する(server: RouteServer, short_deadlines: None):
    def slow_redirect(handler: BaseHTTPRequestHandler) -> None:
        time.sleep(0.15)
        handler.send_response(302)
        handler.send_header("Location", f"/{int(handler.path[1:]) + 1}")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    for index in range(5):
        server.routes[f"/{index}"] = slow_redirect
    server.reply("/5", body=RSS)
    result = check_links.check_url({"filename": "a.md", "url": server.url + "/0"})
    assert result["status"] == "タイムアウト（全体0.4秒）"
    server.requests.clear()
    assert fetch_feed(server.url + "/0")[1]["reason"] == "fetch_exception"
    assert len(server.requests) <= 3


def test_TLSハンドシェイクで応答しない相手を打ち切る(monkeypatch: pytest.MonkeyPatch, short_deadlines: None):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        url = f"https://127.0.0.1:{listener.getsockname()[1]}/"
        started = time.monotonic()
        assert fetch_feed(url)[1]["reason"] == "fetch_exception"
        assert check_links.check_url({"filename": "a.md", "url": url})["status"] == "タイムアウト（全体0.4秒）"
        assert time.monotonic() - started < 2.5


def test_終わらない名前解決を待ち続けない(monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: release.wait(10))
    started = time.monotonic()
    with deadline_scope(started + 0.2), pytest.raises(DeadlineExceededError) as error:
        resolve_and_validate_host("slow-dns.example.com", 80)
    assert time.monotonic() - started < 1
    assert isinstance(error.value, TimeoutError)
    release.set()


def test_RetryAfterに従って停止しない(server: RouteServer):
    url = server.reply("/busy", 503, b"busy", {"Retry-After": "60"})
    started = time.monotonic()
    _, result = fetch_feed(url)
    assert (result["reason"], result["http_status"], result["attempts"]) == ("http_error", 503, 1)
    assert len(server.requests) == 1

    session = create_session(retries=1)
    assert session.get_adapter("https://example.com").max_retries.respect_retry_after_header is False
    with pytest.raises(requests.exceptions.RetryError):
        get(url, session=session)
    assert time.monotonic() - started < 3


def test_リンク確認の最長時間はワークフローの制限に収まる():
    """111件を5並列で確認し、全件が制限時間まで掛かっても、PR 2 で設定する30分に収まる。"""
    entries = len(check_links.load_entries())
    waves = -(-entries // check_links.MAX_WORKERS)
    assert waves * check_links.TOTAL_TIMEOUT_SECONDS <= 20 * 60


# ---------- 容量制限と展開（P2-7 / S8） ----------


def raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return compressor.compress(data) + compressor.flush()


def one_byte_chunks(data: bytes) -> list[bytes]:
    return [data[index : index + 1] for index in range(len(data))]


COMPRESSORS = {
    "": bytes,
    "identity": bytes,
    "gzip": gzip.compress,
    "X-GZIP": gzip.compress,
    "deflate": zlib.compress,
}


@pytest.mark.parametrize("encoding", COMPRESSORS)
def test_上限ちょうどは受け入れ1バイトでも超えれば拒否する(encoding: str):
    compress = COMPRESSORS[encoding]
    data = os.urandom(1000)
    for chunks in ([compress(data)], one_byte_chunks(compress(data))):
        assert decompress_chunks_limited(chunks, encoding=encoding, max_bytes=1000) == data
        with pytest.raises(ResponseTooLargeError):
            decompress_chunks_limited(chunks, encoding=encoding, max_bytes=999)


@pytest.mark.parametrize("compress", [zlib.compress, raw_deflate])
def test_deflateはzlib形式と生データの両方を展開する(compress: Callable[[bytes], bytes]):
    for chunks in ([compress(RSS)], one_byte_chunks(compress(RSS))):
        assert decompress_chunks_limited(chunks, encoding="deflate") == RSS


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_途中で切れた圧縮データはどの位置でも拒否する(encoding: str):
    compressed = COMPRESSORS[encoding](RSS)
    for length in range(1, len(compressed)):
        with pytest.raises(ResponseDecodeError):
            decompress_chunks_limited([compressed[:length]], encoding=encoding)


@pytest.mark.parametrize("encoding", ["gzip, gzip", "gzip,gzip", "br", "zstd", "gzip, br", "compress"])
def test_多段圧縮と未対応の形式を拒否する(encoding: str):
    with pytest.raises(ResponseDecodeError):
        decompress_chunks_limited([gzip.compress(gzip.compress(RSS))], encoding=encoding)


@pytest.mark.parametrize("encoding", ["", "gzip", "deflate", "gzip, gzip", "br"])
def test_空の本文は圧縮指定があっても展開しない(encoding: str):
    assert decompress_chunks_limited([], encoding=encoding) == b""
    assert decompress_chunks_limited([b"", b""], encoding=encoding) == b""


def test_連結されたgzipメンバーを合計の上限つきで展開する():
    first, second = os.urandom(600), os.urandom(400)
    joined = gzip.compress(first) + gzip.compress(second)
    for chunks in ([joined], one_byte_chunks(joined)):
        assert decompress_chunks_limited(chunks, encoding="gzip", max_bytes=1000) == first + second
        with pytest.raises(ResponseTooLargeError):
            decompress_chunks_limited(chunks, encoding="gzip", max_bytes=999)
    assert decompress_chunks_limited([joined + b"\0" * 64], encoding="gzip") == first + second


def test_壊れた2つ目のgzipメンバーや余分なデータを拒否する():
    first, second = gzip.compress(b"first"), gzip.compress(b"second")
    for length in range(1, len(second)):
        with pytest.raises(ResponseDecodeError):
            decompress_chunks_limited([first + second[:length]], encoding="gzip")
    with pytest.raises(ResponseDecodeError):
        decompress_chunks_limited([first + b"garbage"], encoding="gzip")
    with pytest.raises(ResponseDecodeError):
        decompress_chunks_limited([zlib.compress(b"x") + b"garbage"], encoding="deflate")


def test_空のgzipメンバーを送り続ける相手を受信量で打ち切る():
    consumed = 0

    def endless() -> Iterator[bytes]:
        nonlocal consumed
        member = gzip.compress(b"") * 100
        while True:
            consumed += len(member)
            yield member

    with pytest.raises(ResponseTooLargeError):
        decompress_chunks_limited(endless(), encoding="gzip", max_bytes=10_000)
    assert consumed < 20_000


def test_50MiBに膨らむgzip爆弾を上限で止める(server: RouteServer):
    bomb = gzip.compress(b"\0" * (50 * MIB))
    assert len(bomb) < 100_000
    url = server.reply("/bomb", body=bomb, headers={"Content-Encoding": "gzip"})
    articles, result = fetch_feed(url)
    assert articles == []
    assert (result["reason"], result["error_type"]) == ("fetch_exception", "ResponseTooLargeError")
    with get(url) as response, pytest.raises(ResponseTooLargeError):
        read_limited_bytes(response)


def test_5MiBを超える無圧縮の本文を上限で止める(server: RouteServer):
    assert fetch_feed(server.huge("/huge", 200))[1]["error_type"] == "ResponseTooLargeError"
    assert server.sent_bytes <= 30 * MIB


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_identityを求めても圧縮してくるサーバーのフィードを読める(server: RouteServer, encoding: str):
    url = server.reply("/feed", body=COMPRESSORS[encoding](RSS), headers={"Content-Encoding": encoding})
    assert len(fetch_feed(url)[0]) == 1
    assert server.requests[0][2]["Accept-Encoding"] == "identity"
    with get(url) as response:
        assert read_limited_bytes(response) == RSS


def test_ヘッダーを複数に分けた多段圧縮も拒否する(server: RouteServer):
    def send(handler: BaseHTTPRequestHandler) -> None:
        body = gzip.compress(gzip.compress(RSS))
        handler.send_response(200)
        handler.send_header("Content-Encoding", "gzip")
        handler.send_header("Content-Encoding", "gzip")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    server.routes["/feed"] = send
    assert fetch_feed(server.url + "/feed")[1]["error_type"] == "ResponseDecodeError"


def test_エラー応答は本文が壊れていてもHTTPエラーとして記録する(server: RouteServer):
    url = server.reply("/feed", 503, b"broken", {"Content-Encoding": "gzip"}, content_length=100)
    _, result = fetch_feed(url)
    assert (result["reason"], result["http_status"]) == ("http_error", 503)


def test_zlibのflushを呼ばない():
    tree = ast.parse((ROOT / "scripts/_http.py").read_text(encoding="utf-8"))
    assert [node for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "flush"] == []


# ---------- feedparser にローカルファイルを開かせない（P1-2 / G3） ----------


def test_本文がローカルファイルのパスでも開かない(server: RouteServer, tmp_path: Path):
    secret = tmp_path / "secret.xml"
    secret.write_bytes(RSS)
    _, result = fetch_feed(server.reply("/feed", body=str(secret).encode()))
    assert (result["status"], result["reason"]) == ("failed", "invalid_feed")
    for raw in (str(secret).encode(), b"/dev/zero", b"/dev/stdin"):
        assert parse_feed_bytes(raw).entries == []
    parsed = parse_feed_bytes(RSS, {"Content-Type": "application/rss+xml; charset=utf-8"})
    assert [entry.link for entry in parsed.entries] == ["https://example.com/a"]
    assert parsed.headers["content-type"] == "application/rss+xml; charset=utf-8"


@pytest.mark.parametrize(
    "url", ["/etc/passwd", "file:///etc/passwd", "feed:file:///etc/passwd", "httpfoo://evil", "https://", "<rss/>"]
)
def test_不正なフィードURLはfeedparserへ渡さない(url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedparser, "parse", lambda *args, **kwargs: pytest.fail("feedparser を呼び出した"))
    articles, result = fetch_feed(url, retries=3)
    assert articles == []
    assert (result["status"], result["reason"], result["attempts"]) == ("failed", "config_error", 0)


def test_相対リンクをリダイレクト後のURLで解決する(server: RouteServer):
    body = RSS.replace(b"https://example.com/a", b"/posts/1")
    server.reply("/blog/feed", body=body)
    articles, result = fetch_feed(server.reply("/feed", 301, headers={"Location": "/blog/feed"}))
    assert [article["url"] for article in articles] == [f"{server.url}/posts/1"]
    assert result["status"] == "succeeded"


def test_IncompleteReadは例外の種類としてHTTPExceptionのまま届く():
    """_rss_status が取得失敗と判定する前提を固定する。"""
    with pytest.raises(http.client.HTTPException):
        list(_http._iter_body(lambda size: b"", 10))
