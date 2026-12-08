"""記事の URL を検証し、生成した HTML に元記事リンクを表示する。"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from bs4 import BeautifulSoup
from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.files import File
from mkdocs.structure.pages import Page

from scripts.mkdocs_hooks import on_page_content
from scripts.prepare_site_docs import SITE_DOCS_DIR, STATIC_PAGES

SOURCE_LINK_LABEL = "元記事を読む"
HTTPS_URL = "https://example.com/記事?a=1&b=O'Reilly#section"
HTTP_URL = "http://example.com:8080/article"


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"url": None},
        {"url": 42},
        {"url": ["https://example.com"]},
        {"url": ""},
        {"url": "javascript:alert(1)"},
        {"url": "data:text/html,test"},
        {"url": "//example.com/article"},
        {"url": "https:///article"},
        {"url": "https://[broken"},
        {"url": "https://example.com:65536/article"},
        {"url": "https://example.com/invalid%ZZ"},
        {"url": "https://example.com%2finvalid/article"},
        {"url": "https://example.com%FF/article"},
        {"url": "https://exam\nple.com/article"},
        {"url": 'https://example.com/" onclick="alert(1)'},
        {"url": "https://trusted@localhost/article"},
        {"url": "https://user:pass@localhost/article"},
        {"url": "https://example.com:0/article"},
        {"url": "https://example.com%ef%bc%8fbad/article"},
        {"url": "https://example.com'foo/article"},
        {"url": "https://foo;bar/article"},
        {"url": "https://ex\u202eample.com/article"},
        {"url": "https://[invalid]/article"},
    ],
)
def test_invalid_source_url_keeps_article_html(metadata):
    page = Page(None, File("entries/example.md", ".", "site", True), MkDocsConfig())
    page.meta = metadata

    assert on_page_content("<p>本文</p>", page=page) == "<p>本文</p>"


def test_strict_build_renders_source_links_only_for_valid_entries(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for name in ("mkdocs.yml", "scripts/mkdocs_hooks.py", "scripts/prepare_site_docs.py"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)

    for name in STATIC_PAGES:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"---\nurl: {HTTP_URL}\n---\n# 固定ページ\n", encoding="utf-8")

    entries = tmp_path / "entries"
    entries.mkdir()
    cases = {
        "https": ({"url": HTTPS_URL}, HTTPS_URL),
        "http": ({"url": HTTP_URL}, HTTP_URL),
        "missing": ({}, None),
        "invalid": ({"url": "javascript:alert(1)"}, None),
    }
    for name, (metadata, _) in cases.items():
        frontmatter = yaml.safe_dump(metadata, allow_unicode=True)
        (entries / f"{name}.md").write_text(f"---\n{frontmatter}---\n# 記事\n\n記事の本文\n", encoding="utf-8")
    (tmp_path / SITE_DOCS_DIR).mkdir()

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    for name, (_, expected_url) in cases.items():
        html = (tmp_path / "site" / "entries" / name / "index.html").read_text(encoding="utf-8")
        article = BeautifulSoup(html, "html.parser").select_one("article")
        assert article is not None
        assert article.find("p", string="記事の本文") is not None
        links = article.find_all("a", string=SOURCE_LINK_LABEL)
        assert [link["href"] for link in links] == ([expected_url] if expected_url else [])

    home = (tmp_path / "site/index.html").read_text(encoding="utf-8")
    assert not BeautifulSoup(home, "html.parser").find("a", string=SOURCE_LINK_LABEL)


def test_valid_source_url_is_escaped_in_raw_html():
    page = Page(None, File("entries/example.md", ".", "site", True), MkDocsConfig())
    page.meta = {"url": "https://example.com/a?x=1&copy=2&q=O'Reilly"}

    html = on_page_content("<p>本文</p>", page=page)

    assert html.endswith(
        '<p><a href="https://example.com/a?x=1&amp;copy=2&amp;q=O&#x27;Reilly">元記事を読む</a></p>'
    )
