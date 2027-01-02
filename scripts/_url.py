"""URL検証・正規化の共通モジュール。"""

import ipaddress
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

# 空白・制御文字・双方向制御・不可視文字・HTML/Markdownを壊す文字・サロゲート・不完全な%表記。
_INVALID_URL_CHARACTERS = re.compile(
    r'[\s\x00-\x1f\x7f-\x9f"<>\\^`{|}'
    "\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ud800-\udfff\ufffe\uffff"
    r"]|%(?![0-9A-Fa-f]{2})"
)
# IDNA処理でドットへ変換され、見た目と異なるホストになる文字。
_CONFUSABLE_DOTS = re.compile("[\u3002\uff0e\uff61]")
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
_MAX_HOSTNAME_LENGTH = 253
_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid")


def _is_valid_hostname(hostname: str) -> bool:
    """IPリテラル、または IDNA で表現できるホスト名かを判定する。末尾ドットは認めない。"""
    if "%" in hostname or _CONFUSABLE_DOTS.search(hostname):
        return False
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        return True
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    return len(ascii_hostname) <= _MAX_HOSTNAME_LENGTH and _HOSTNAME.fullmatch(ascii_hostname) is not None


def is_safe_http_url(url: object, *, require_https: bool = False, allow_userinfo: bool = False) -> bool:
    """保存・表示・取得に使ってよい HTTP(S) URL かを構文だけで判定する。

    内部アドレスへの到達可否は名前解決後でないと分からないため、接続時に _http.py が検証する。
    """
    if not isinstance(url, str) or not url or _INVALID_URL_CHARACTERS.search(url):
        return False
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port  # 範囲外・非数値のポートは参照時に ValueError になる
    except ValueError:
        return False
    if parsed.scheme not in (("https",) if require_https else ("http", "https")):
        return False
    if "@" in parsed.netloc and not allow_userinfo:
        return False
    return port != 0 and bool(hostname) and _is_valid_hostname(hostname)


def _normalize_path(path: str) -> str:
    """末尾のスラッシュと、最後の区切り以降の `;` パラメータを除く。"""
    while True:
        parent, slash, name = path.rstrip("/").rpartition("/")
        stripped = f"{parent}{slash}{name.partition(';')[0]}"
        # `/a;x/` のように片方を除くともう片方が末尾に現れるため、変わらなくなるまで繰り返す。
        if stripped == path:
            return path
        path = stripped


def normalize_url(url: str) -> str:
    """URLを正規化する。HTTP(S) として不正な入力は、前後の空白だけを除いて返す。

    - http → https に統一
    - www. を除去
    - 末尾スラッシュを除去
    - UTM/fbclid/gclid 等のトラッキングパラメータを除去
    - 認証情報・既定ポートを除去
    - クエリをキー順に整列（同じキーの値の順序は維持）

    重複判定のキーになるため、結果を再度正規化しても変わらない。
    """
    url = url.strip()
    if not is_safe_http_url(url, allow_userinfo=True):
        return url
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    while host.startswith("www."):
        host = host[4:]
    if ":" in host:
        host = f"[{host}]"
    # スキームを https に統一するため、443 は元のスキームによらず既定ポートになる。
    if parsed.port is not None and parsed.port != 443 and (parsed.scheme, parsed.port) != ("http", 80):
        host = f"{host}:{parsed.port}"
    # UTM等のトラッキングパラメータを除去
    params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PREFIXES)
    ]
    params.sort(key=lambda item: item[0])
    normalized = f"https://{host}{_normalize_path(parsed.path)}"
    if params:
        normalized += f"?{urlencode(params)}"
    return normalized
