"""公開用の文書を同期し、記事ページに元記事リンクを添える。"""

import re
import subprocess
import sys
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from mkdocs.structure.pages import Page

INVALID_URL_CHARACTERS = re.compile(r'[\s\x00-\x1f\x7f"<>\\^`{|}]|%(?![0-9A-Fa-f]{2})')


def on_pre_build(config):
    """MkDocs の再ビルド前に、変更された文書だけを同期する。"""
    script = Path(__file__).resolve().with_name("prepare_site_docs.py")
    subprocess.run([sys.executable, str(script)], check=True)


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
        # 不正なポートは port を参照したときに検出される。
        _ = parsed_url.port
        if "%" in hostname:
            decoded_host = unquote(hostname, errors="strict")
            if INVALID_URL_CHARACTERS.search(decoded_host) or any(char in decoded_host for char in "/:#?@[]%"):
                return html
    except ValueError:
        return html

    return f'{html}\n<p><a href="{escape(source_url, quote=True)}">元記事を読む</a></p>'
