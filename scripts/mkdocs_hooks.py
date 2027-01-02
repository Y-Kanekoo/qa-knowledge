"""公開用の文書を同期し、記事ページに元記事リンクを添える。"""

import re
import subprocess
import sys
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from mkdocs.structure.pages import Page

INVALID_URL_CHARACTERS = re.compile(
    r'[\s\x00-\x1f\x7f\x80-\x9f"<>\\^`{|}'
    "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
    r"]|%(?![0-9A-Fa-f]{2})"
)
# ホスト名は ASCII の英数字・ハイフン・ドットだけを許す（IPv6 などの角括弧表記も対象外）。
VALID_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*")


def on_pre_build(config):
    """MkDocs の再ビルド前に、変更された文書だけを同期する。"""
    script = Path(__file__).resolve().with_name("prepare_site_docs.py")
    subprocess.run([sys.executable, str(script)], check=True)


def on_page_markdown(markdown: str, *, page: Page, **kwargs: object) -> str:
    """記事の題名を HTML エスケープする。

    Material は題名を <h1>・<title>・ナビゲーションへエスケープせずに出力するため、
    テンプレートへ渡る前の meta で処理する。
    """
    title = page.meta.get("title")
    if Path(page.file.src_uri).parent == Path("entries") and isinstance(title, str):
        page.meta["title"] = escape(title, quote=False)
    return markdown


def on_page_content(html: str, *, page: Page, **kwargs: object) -> str:
    """記事本文の末尾に frontmatter の元記事リンクを追加する。"""
    if Path(page.file.src_uri).parent != Path("entries"):
        return html

    source_url = page.meta.get("url")
    if not isinstance(source_url, str) or INVALID_URL_CHARACTERS.search(source_url):
        return html

    try:
        parsed_url = urlsplit(source_url)
        hostname = parsed_url.hostname
        if parsed_url.scheme not in {"http", "https"} or not hostname:
            return html
        # 認証情報つきの URL は表示先を誤認させるため表示しない。
        if parsed_url.username is not None or parsed_url.password is not None:
            return html
        # 不正なポートは port を参照したときに検出される。0 も宛先として無効。
        if parsed_url.port == 0:
            return html
        if not VALID_HOSTNAME.fullmatch(hostname):
            return html
    except ValueError:
        return html

    return f'{html}\n<p><a href="{escape(source_url, quote=True)}" rel="noopener noreferrer">元記事を読む</a></p>'
