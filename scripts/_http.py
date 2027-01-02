"""共通HTTP通信モジュール。

外部サイトへの通信（RSS取得・リンク確認・骨格生成）に、次の防御をまとめて適用する。

- SSRF対策: 名前解決した全IPを検証し、検証済みのIPへ直接接続する（リダイレクト先も同じ）
- 制限時間: 名前解決・接続・TLS・ヘッダー受信・本文受信の合計時間に上限を設ける
- 容量制限: 本文を上限付きで読み、圧縮データも上限付きで展開する
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import os
import socket
import ssl
import string
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urljoin, urlsplit

import certifi
import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from scripts._url import is_safe_http_url
except ImportError:
    from _url import is_safe_http_url

if TYPE_CHECKING:
    import feedparser

# テスト専用。1 のときだけループバックへの接続を許す（他の内部アドレスは許さない）。
ALLOW_LOOPBACK_ENV = "QA_KNOWLEDGE_ALLOW_LOOPBACK"

DEFAULT_SOCKET_TIMEOUT = 10.0
FEED_TOTAL_TIMEOUT = 30.0
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
CHUNK_SIZE = 16 * 1024
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# ipaddress の分類だけでは塞げない宛先。
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "168.63.129.16/32",  # Azure の内部エンドポイント
        "100.64.0.0/10",  # CGNAT（一部クラウドのメタデータを含む）
        "64:ff9b::/96",  # NAT64（IPv4 を埋め込める）
        "64:ff9b:1::/48",  # ローカル用 NAT64
        "2001::/32",  # Teredo（IPv4 を埋め込める）
        "2002::/16",  # 6to4（IPv4 を埋め込める）
    )
)

_ResolvedAddress = tuple[socket.AddressFamily, socket.SocketKind, int, tuple[Any, ...]]


# ---------- 例外 ----------
# RequestException は OSError の派生。requests 側の except と urllib 側の except の両方で捕捉できる。


class BlockedDestinationError(requests.exceptions.RequestException):
    """内部アドレスや不正なURLへの接続を拒否した。"""


class ResponseTooLargeError(requests.exceptions.RequestException):
    """本文（展開後）が上限を超えた。"""


class ResponseDecodeError(requests.exceptions.RequestException):
    """圧縮された本文を正しく展開できない。"""


class DeadlineExceededError(requests.exceptions.Timeout, TimeoutError):
    """通信全体の制限時間を超えた。"""


class _BlockedInPool(urllib3.exceptions.HTTPError):
    """BlockedDestinationError を urllib3 の再試行対象にせず、アダプターまで運ぶ。"""


# ---------- 通信全体の制限時間 ----------

_active_deadline: ContextVar[float | None] = ContextVar("qa_knowledge_http_deadline", default=None)


@contextmanager
def deadline_scope(deadline: float | None) -> Iterator[None]:
    """この中で行う通信すべてに、time.monotonic() 基準の期限を適用する。"""
    token = _active_deadline.set(deadline)
    try:
        yield
    finally:
        _active_deadline.reset(token)


def _limit_to_deadline(timeout: float | None) -> float:
    """1回の待ち時間を残り時間以下にする。残りがなければ例外にする。"""
    limit = timeout if isinstance(timeout, (int, float)) else DEFAULT_SOCKET_TIMEOUT
    deadline = _active_deadline.get()
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceededError("通信全体の制限時間を超えました")
    return min(limit, remaining)


class _DeadlineReader(io.RawIOBase):
    """受信のたびに、ソケットのタイムアウトを残り時間へ縮める。

    ソケットのタイムアウトは1回の受信にしか効かない。1バイトずつ送り続ける相手を止めるには、
    ヘッダー・本文の区別なく受信ごとに残り時間を反映する必要がある。
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__()
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(_limit_to_deadline(self._sock.gettimeout()))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _DeadlineHTTPResponse(http.client.HTTPResponse):
    """ステータス行・ヘッダー・本文の受信すべてに期限を適用する。"""

    def __init__(self, sock: socket.socket, *args: Any, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp.close()
        self.fp = io.BufferedReader(_DeadlineReader(sock))


# ---------- SSRF対策 ----------


def is_allowed_ip(ip_text: str, *, allow_loopback: bool | None = None) -> bool:
    """接続してよい公開IPアドレスかを判定する。判断できないものは拒否する。"""
    if "%" in ip_text:
        return False
    try:
        address = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_loopback:
        return os.environ.get(ALLOW_LOOPBACK_ENV) == "1" if allow_loopback is None else allow_loopback
    if (
        not address.is_global
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    # 廃止済みのサイトローカル fec0::/10 は、ipaddress では is_global が真になる。
    if isinstance(address, ipaddress.IPv6Address) and address.is_site_local:
        return False
    return not any(address in network for network in _BLOCKED_NETWORKS)


def _getaddrinfo_within_deadline(host: str, port: int) -> list[tuple[Any, ...]]:
    """名前解決の待ち時間を制限する。

    getaddrinfo は途中で中断できないため、別スレッドで実行して待つ側だけを打ち切る。
    打ち切った後も、スレッド自体は OS のリゾルバーが諦めるまで残る（プロセスの終了は妨げない）。
    """
    future: Future[list[tuple[Any, ...]]] = Future()

    def resolve() -> None:
        try:
            future.set_result(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except BaseException as exc:
            future.set_exception(exc)

    timeout = _limit_to_deadline(DEFAULT_SOCKET_TIMEOUT)
    threading.Thread(target=resolve, name="qa-knowledge-dns", daemon=True).start()
    try:
        return future.result(timeout)
    except FutureTimeoutError as exc:
        raise DeadlineExceededError("名前解決の制限時間を超えました") from exc
    except UnicodeError as exc:
        raise socket.gaierror(socket.EAI_NONAME, "ホスト名が不正です") from exc


def resolve_and_validate_host(host: str, port: int) -> list[_ResolvedAddress]:
    """ホストを1回だけ名前解決し、全IPを検証して返す。1件でも許可外なら全体を拒否する。"""
    resolved: list[_ResolvedAddress] = []
    for family, kind, proto, _, sockaddr in _getaddrinfo_within_deadline(host.strip("[]"), port):
        if family not in (socket.AF_INET, socket.AF_INET6) or not is_allowed_ip(str(sockaddr[0])):
            raise BlockedDestinationError("許可されていない宛先への接続を拒否しました")
        resolved.append((family, kind, proto, sockaddr))
    if not resolved:
        raise socket.gaierror(socket.EAI_NONAME, "接続先のアドレスがありません")
    return resolved


def create_pinned_connection(
    address: tuple[str, int],
    timeout: float | None = DEFAULT_SOCKET_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """検証済みのIPへ直接接続する。socket.create_connection と同じ引数で置き換えられる。

    検証と接続で名前解決を分けないため、間にDNSの応答を差し替えられても影響を受けない。
    TLS の SNI と証明書検証は呼び出し元が元のホスト名で行う（ここではIPを渡さない）。
    """
    last_error = OSError("接続できませんでした")
    for family, kind, proto, sockaddr in resolve_and_validate_host(*address):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(_limit_to_deadline(timeout))
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sockaddr)
            # 接続で減った残り時間を、続く TLS ハンドシェイクへ反映する。
            sock.settimeout(_limit_to_deadline(timeout))
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
        except BaseException:
            sock.close()
            raise
    raise last_error


# ---------- 本文の上限付き読み取り ----------


def _select_wbits(encoding: str, header: bytes) -> int:
    """圧縮形式に合う zlib の wbits を返す。"""
    if encoding in ("gzip", "x-gzip"):
        return 16 + zlib.MAX_WBITS
    # deflate は zlib 形式が正しいが、ヘッダーのない生データを送るサーバーもある（RFC 1950 で判別）。
    has_zlib_header = header[0] & 0x0F == 8 and int.from_bytes(header[:2], "big") % 31 == 0
    return zlib.MAX_WBITS if has_zlib_header else -zlib.MAX_WBITS


def decompress_chunks_limited(
    raw_chunks: Iterable[bytes],
    *,
    encoding: str,
    max_bytes: int = MAX_BODY_BYTES,
    deadline: float | None = None,
) -> bytes:
    """本文を読み切り、必要なら展開する。展開後が max_bytes を超えた時点で中断する。

    対応するのは無圧縮と1段の gzip / deflate だけ。連結された複数の gzip メンバーも展開する。
    zlib の flush() は残りを無制限に展開するため使わない。完結したかは eof で確かめる。
    """
    encoding = encoding.strip().lower()
    compressed = encoding not in ("", "identity")
    # 空のメンバーを送り続ける相手に備え、圧縮側の受信量にも上限を置く。
    max_raw_bytes = max_bytes + max_bytes // 100 + 1024 if compressed else max_bytes
    raw_bytes = 0
    members = 0
    pending = b""
    output = bytearray()
    inflater: Any = None

    for chunk in raw_chunks:
        if deadline is not None and time.monotonic() >= deadline:
            raise DeadlineExceededError("通信全体の制限時間を超えました")
        if not chunk:
            continue
        raw_bytes += len(chunk)
        if raw_bytes > max_raw_bytes:
            raise ResponseTooLargeError("応答本文が上限を超えました")
        if not compressed:
            output += chunk
            continue
        if encoding not in ("gzip", "x-gzip", "deflate"):
            raise ResponseDecodeError("対応していない Content-Encoding です")

        pending += chunk
        while pending:
            if inflater is None:
                if members:
                    if encoding == "deflate":
                        raise ResponseDecodeError("圧縮データの後に余分なデータがあります")
                    pending = pending.lstrip(b"\0")  # gzip 末尾のゼロ詰めは正当
                if len(pending) < 2:
                    break  # 形式の判別に2バイト必要なため、次の受信を待つ
                inflater = zlib.decompressobj(_select_wbits(encoding, pending))
            try:
                # 上限より1バイト多く求め、超過したかを同時に確かめる（0 は無制限の意味になる）。
                output += inflater.decompress(pending, max_bytes - len(output) + 1)
            except zlib.error as exc:
                raise ResponseDecodeError("圧縮データが壊れています") from exc
            if len(output) > max_bytes:
                raise ResponseTooLargeError("展開後の本文が上限を超えました")
            pending = inflater.unconsumed_tail
            if inflater.eof:
                pending = inflater.unused_data
                inflater = None
                members += 1

    if inflater is not None or pending:
        raise ResponseDecodeError("圧縮データが途中で切れています")
    return bytes(output)


def _iter_body(read1: Callable[[int], bytes], expected_bytes: int | None) -> Iterator[bytes]:
    """届いた分ずつ返す。Content-Length に満たないまま終わったら例外にする。

    read1() は接続が途中で切れても空を返すだけなので、ここで確かめないと欠けた本文が成功になる。
    """
    received = 0
    while chunk := read1(CHUNK_SIZE):
        received += len(chunk)
        yield chunk
    if expected_bytes is not None and received < expected_bytes:
        raise http.client.IncompleteRead(b"", expected_bytes - received)


def read_limited_bytes(
    response: requests.Response, *, max_bytes: int = MAX_BODY_BYTES, deadline: float | None = None
) -> bytes:
    """stream=True で受けた応答の本文を上限付きで読む。応答は呼び出し元が閉じる。"""
    raw = response.raw
    chunks = _iter_body(lambda size: raw.read1(size, decode_content=False), raw.length_remaining)
    with deadline_scope(deadline):
        try:
            return decompress_chunks_limited(
                chunks,
                encoding=response.headers.get("Content-Encoding", ""),
                max_bytes=max_bytes,
                deadline=deadline,
            )
        except urllib3.exceptions.TimeoutError as exc:
            raise requests.exceptions.ReadTimeout("本文の受信がタイムアウトしました") from exc
        except (urllib3.exceptions.HTTPError, http.client.HTTPException) as exc:
            raise requests.exceptions.ChunkedEncodingError("本文を最後まで受信できませんでした") from exc


# ---------- requests ----------


class _PinnedPoolConnectionMixin:
    """urllib3 の接続のうち、ソケットの作成と受信だけを差し替える。"""

    response_class = _DeadlineHTTPResponse

    def _new_conn(self) -> socket.socket:
        try:
            sock = create_pinned_connection((self._dns_host, self.port), self.timeout, self.source_address)
        except BlockedDestinationError as exc:
            raise _BlockedInPool(str(exc)) from exc
        except socket.gaierror as exc:
            raise urllib3.exceptions.NameResolutionError(self.host, self, exc) from exc
        except TimeoutError as exc:
            raise urllib3.exceptions.ConnectTimeoutError(self, "接続がタイムアウトしました") from exc
        except OSError as exc:
            raise urllib3.exceptions.NewConnectionError(self, "接続できませんでした") from exc
        for option in self.socket_options or ():
            sock.setsockopt(*option)
        return sock

    def getresponse(self) -> urllib3.HTTPResponse:
        response = super().getresponse()
        # urllib3 は再試行の前に本文を最後まで読み捨てる。巨大な本文を避けるため接続ごと破棄する。
        response.drain_conn = response.close
        return response


class _PinnedPoolHTTPConnection(_PinnedPoolConnectionMixin, urllib3.connection.HTTPConnection):
    pass


class _PinnedPoolHTTPSConnection(_PinnedPoolConnectionMixin, urllib3.connection.HTTPSConnection):
    pass


class _PinnedHTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _PinnedPoolHTTPConnection


class _PinnedHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _PinnedPoolHTTPSConnection


class _DeadlineRetry(Retry):
    """再試行前の待機を残り時間以下にする。"""

    def get_backoff_time(self) -> float:
        backoff = super().get_backoff_time()
        deadline = _active_deadline.get()
        return backoff if deadline is None else min(backoff, max(0.0, deadline - time.monotonic()))


class _SafeHTTPAdapter(HTTPAdapter):
    """全リクエスト（リダイレクト先を含む）で、URLの検証と検証済みIPへの接続を強制する。"""

    def __init__(self, *, default_timeout: float, max_retries: Retry) -> None:
        self._default_timeout = default_timeout
        super().__init__(max_retries=max_retries)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PinnedHTTPConnectionPool,
            "https": _PinnedHTTPSConnectionPool,
        }

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: bool | str = True,
        cert: Any = None,
        proxies: Mapping[str, str] | None = None,
    ) -> requests.Response:
        if not is_safe_http_url(request.url):
            raise BlockedDestinationError("安全でないURLへの接続を拒否しました", request=request)
        try:
            # プロキシ経由では接続先IPを検証できないため、指定されても使わない。
            return super().send(
                request,
                stream=stream,
                timeout=self._default_timeout if timeout is None else timeout,
                verify=verify,
                cert=cert,
                proxies=None,
            )
        except _BlockedInPool as exc:
            raise BlockedDestinationError(str(exc), request=request) from exc


class _SafeSession(requests.Session):
    """自動リダイレクトを行わないセッション。

    requests は allow_redirects=False でも、次の転送先を計算する際にリダイレクト応答の本文を
    すべて読み込む。転送先なしとして扱わせ、本文を読まない request_following_redirects() に任せる。
    """

    def get_redirect_target(self, resp: requests.Response) -> None:
        return None


def create_session(timeout: float = DEFAULT_SOCKET_TIMEOUT, retries: int = 3) -> requests.Session:
    """リトライ付きHTTPセッションを作成する。

    環境変数のプロキシ・認証情報は使わない。リダイレクトは自動では辿らないため、
    辿る必要があれば request_following_redirects() を使う。

    Args:
        timeout: デフォルトタイムアウト秒数。用途に応じて呼び出し側で上書き可能。
        retries: 最大リトライ回数。
    """
    session = _SafeSession()
    session.trust_env = False
    session.max_redirects = MAX_REDIRECTS
    session.headers["Accept-Encoding"] = "identity"
    retry = _DeadlineRetry(
        total=retries,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        # 相手が指定した秒数だけ待つと、長時間停止させられる。
        respect_retry_after_header=False,
    )
    adapter = _SafeHTTPAdapter(default_timeout=timeout, max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def request_following_redirects(
    send: Callable[..., requests.Response],
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: float,
    deadline: float,
) -> requests.Response:
    """session.get / session.head でリダイレクトを手動で辿り、本文未読の最終応答を返す。

    リダイレクト応答は本文を読まずに閉じる。転送先のURLとIPは毎回アダプターが検証する。
    期限は再試行と全ホップで共有する。応答は呼び出し元が閉じる。
    """
    with deadline_scope(deadline):
        for _ in range(MAX_REDIRECTS + 1):
            _limit_to_deadline(timeout)
            try:
                response = send(url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
            except requests.exceptions.RequestException as exc:
                # 期限切れは再試行の中で接続エラーに包まれるため、種類を復元する。
                if time.monotonic() >= deadline:
                    raise DeadlineExceededError("通信全体の制限時間を超えました") from exc
                raise
            location = response.headers.get("Location") if response.status_code in REDIRECT_STATUSES else None
            if not location:
                return response
            response.close()
            try:
                # ヘッダーは latin-1 で復号されているため、元のバイト列のままパーセントエンコードする。
                url = urljoin(url, quote(location, safe=string.punctuation, encoding="latin-1"))
            except ValueError as exc:
                raise requests.exceptions.InvalidURL("リダイレクト先のURLが不正です") from exc
    raise requests.exceptions.TooManyRedirects(f"リダイレクトが {MAX_REDIRECTS} 回を超えました")


# ---------- urllib / feedparser ----------


class _PinnedHTTPConnection(http.client.HTTPConnection):
    response_class = _DeadlineHTTPResponse

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = create_pinned_connection


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """ソケットの作成だけを差し替える。SNI と証明書の検証は標準実装が元のホスト名で行う。"""

    response_class = _DeadlineHTTPResponse

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = create_pinned_connection


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        with deadline_scope(self._deadline):
            return self.do_open(_PinnedHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, deadline: float) -> None:
        self._tls_context = ssl.create_default_context(cafile=certifi.where())
        super().__init__(context=self._tls_context)
        self._deadline = deadline

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        with deadline_scope(self._deadline):
            return self.do_open(_PinnedHTTPSConnection, req, context=self._tls_context)


class _DisabledFTPHandler(urllib.request.FTPHandler):
    def ftp_open(self, req: urllib.request.Request) -> None:
        raise urllib.error.URLError("ftp は使用できません")


class _DisabledFileHandler(urllib.request.FileHandler):
    def file_open(self, req: urllib.request.Request) -> None:
        raise urllib.error.URLError("file は使用できません")


class _DisabledDataHandler(urllib.request.DataHandler):
    def data_open(self, req: urllib.request.Request) -> None:
        raise urllib.error.URLError("data は使用できません")


class _BoundedHTTPResponse:
    """本文の読み取りに容量と時間の上限を課す、urllib 互換の応答。

    成功（2xx）以外の本文は読まずに空として扱う。Content-Encoding は展開を済ませた時点で
    意味を失うため取り除く（残すと feedparser が上限なしで再度展開する）。
    """

    def __init__(self, response: http.client.HTTPResponse, *, max_bytes: int, deadline: float) -> None:
        self._response = response
        self._max_bytes = max_bytes
        self._deadline = deadline
        # feedparser はリダイレクト後の応答の status を 30x に書き換えるため、判定は先に済ませる。
        self._has_body = 200 <= response.status < 300
        self._encoding = ",".join(response.headers.get_all("Content-Encoding", []))
        del response.headers["Content-Encoding"]
        self.headers = response.headers
        self.url = response.url
        self.status = self.code = response.status
        self.reason = self.msg = response.reason

    def info(self) -> http.client.HTTPMessage:
        return self.headers

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.code

    def read(self) -> bytes:
        if not self._has_body:
            self.close()
            return b""
        self._has_body = False
        try:
            with deadline_scope(self._deadline):
                return decompress_chunks_limited(
                    _iter_body(self._response.read1, self._response.length),
                    encoding=self._encoding,
                    max_bytes=self._max_bytes,
                    deadline=self._deadline,
                )
        finally:
            self.close()

    def close(self) -> None:
        self._response.close()


def _origin(url: str) -> tuple[str, str | None, int]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


class _BoundedFeedHandler(urllib.request.BaseHandler):
    """リクエストの検証・調整と、応答への上限の適用を全ホップで行う。"""

    def __init__(self, *, socket_timeout: float, max_bytes: int, deadline: float) -> None:
        self._socket_timeout = socket_timeout
        self._max_bytes = max_bytes
        self._deadline = deadline
        self._trusted_origins: set[tuple[str, str | None, int]] = set()

    def http_request(self, req: urllib.request.Request) -> urllib.request.Request:
        # フィードURLの認証情報は feedparser が Authorization へ移すため、ここには残らない。
        if not is_safe_http_url(req.full_url):
            raise urllib.error.URLError("安全でないURLへの接続を拒否しました")
        origin = _origin(req.full_url)
        if not self._trusted_origins:
            self._trusted_origins.add(origin)
            if origin[0] == "http" and origin[2] == 80:
                self._trusted_origins.add(("https", origin[1], 443))  # 同じホストの HTTPS 化は許す
        if origin not in self._trusted_origins:
            req.remove_header("Authorization")
        req.add_header("Accept-encoding", "identity")
        req.timeout = self._socket_timeout
        return req

    def http_response(
        self, req: urllib.request.Request, response: http.client.HTTPResponse
    ) -> _BoundedHTTPResponse | http.client.HTTPResponse:
        return _BoundedHTTPResponse(response, max_bytes=self._max_bytes, deadline=self._deadline)

    https_request = http_request
    https_response = http_response


def build_safe_feed_handlers(
    *,
    socket_timeout: float = DEFAULT_SOCKET_TIMEOUT,
    total_timeout: float = FEED_TOTAL_TIMEOUT,
    max_bytes: int = MAX_BODY_BYTES,
) -> list[urllib.request.BaseHandler]:
    """feedparser.parse(url, handlers=...) へ渡す安全なハンドラーを作る。

    制限時間は呼び出した時点から数え、リダイレクトを含む1回の取得で共有する。
    使い回さず、取得ごとに作り直すこと。
    """
    deadline = time.monotonic() + total_timeout
    return [
        urllib.request.ProxyHandler({}),
        _DisabledFTPHandler(),
        _DisabledFileHandler(),
        _DisabledDataHandler(),
        _SafeHTTPHandler(deadline),
        _SafeHTTPSHandler(deadline),
        _BoundedFeedHandler(socket_timeout=socket_timeout, max_bytes=max_bytes, deadline=deadline),
    ]


def parse_feed_bytes(raw_bytes: bytes, response_headers: Mapping[str, str] | None = None) -> feedparser.FeedParserDict:
    """取得済みのフィード本文を解析する。

    feedparser.parse() は str / bytes をファイルパスとしても解釈し、ローカルファイルを開く。
    外部由来の本文は必ずこの関数を通し、BytesIO で包んで渡す。
    """
    # リンク確認だけを行うワークフローには feedparser が入っていない。
    import feedparser

    headers = {name.lower(): value for name, value in (response_headers or {}).items()}
    return feedparser.parse(io.BytesIO(raw_bytes), response_headers=headers)
