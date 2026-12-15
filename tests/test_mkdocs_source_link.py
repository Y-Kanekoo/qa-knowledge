"""記事の URL を検証し、生成した HTML に元記事リンクを表示する。"""

import shutil
import subprocess
import sys
from pathlib import Path

import frontmatter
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
        {"url": "   "},
        {"url": "javascript:alert(1)"},
        {"url": "JAVASCRIPT:alert(1)"},
        {"url": "data:text/html,test"},
        {"url": "vbscript:msgbox(1)"},
        {"url": "blob:https://example.com/550e8400-e29b-41d4-a716-446655440000"},
        {"url": "file:///etc/passwd"},
        {"url": "example.com/article"},
        {"url": "//example.com/article"},
        {"url": "https:///article"},
        {"url": "https://[broken"},
        {"url": "https://example.com:65536/article"},
        {"url": "https://example.com/invalid%ZZ"},
        {"url": "https://example.com%2finvalid/article"},
        {"url": "https://example.com%2eevil.com/article"},
        {"url": "https://%65xample.com/article"},
        {"url": "https://example.com%FF/article"},
        {"url": "https://exam\nple.com/article"},
        {"url": "https://example.com/a\x00b"},
        {"url": "https://example.com/a\x80b"},
        {"url": "https://example.com/article?a=\x9f1"},
        {"url": "https://example.com/article#\x85sec"},
        {"url": "https://example.com/safe\u202egnp.exe"},
        {"url": "https://example.com/\u2066article\u2069"},
        {"url": "https://example.com/article?a=\u200f1"},
        {"url": "https://example.com/article?a=\u200e1"},
        {"url": "https://example.com/article#\u061csec"},
        {"url": "https://example.com/article#\u202asec"},
        {"url": "https://example.com/a<b>c"},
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
        "vbscript": ({"url": "vbscript:msgbox(1)"}, None),
        "blob": ({"url": "blob:https://example.com/item"}, None),
        "file": ({"url": "file:///etc/passwd"}, None),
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
        if expected_url:
            assert links[0].get("rel") == ["noopener", "noreferrer"]
        for anchor in article.find_all("a", href=True):
            href = anchor["href"].strip().lower()
            assert not href.startswith(("javascript:", "data:", "vbscript:", "blob:", "file:"))

    home = (tmp_path / "site/index.html").read_text(encoding="utf-8")
    assert not BeautifulSoup(home, "html.parser").find("a", string=SOURCE_LINK_LABEL)


def test_valid_source_url_is_escaped_in_raw_html():
    page = Page(None, File("entries/example.md", ".", "site", True), MkDocsConfig())
    page.meta = {"url": "https://example.com/a?x=1&copy=2&q=O'Reilly"}

    html = on_page_content("<p>本文</p>", page=page)

    expected = (
        '<p><a href="https://example.com/a?x=1&amp;copy=2&amp;q=O&#x27;Reilly"'
        ' rel="noopener noreferrer">元記事を読む</a></p>'
    )
    assert html.endswith(expected)


def test_strict_build_renders_source_links_for_all_real_entries(tmp_path):
    """実 entries/ 全体に対して strict build と生成 HTML の元記事リンク・内部リンクを検証する。"""
    root = Path(__file__).resolve().parents[1]
    for name in ("mkdocs.yml", "scripts/mkdocs_hooks.py", "scripts/prepare_site_docs.py"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)

    for name in STATIC_PAGES:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)

    real_entries = sorted(p for p in (root / "entries").glob("*.md") if p.name != "_template.md")
    assert len(real_entries) >= 110

    entries_dir = tmp_path / "entries"
    entries_dir.mkdir()
    for source in real_entries:
        shutil.copyfile(source, entries_dir / source.name)
    (tmp_path / SITE_DOCS_DIR).mkdir()

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    for source in real_entries:
        post = frontmatter.load(source)
        expected_url = post.metadata["url"]
        html_path = tmp_path / "site" / "entries" / source.stem / "index.html"
        assert html_path.is_file(), f"生成 HTML が見つかりません: {source.name}"

        article = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser").select_one("article")
        assert article is not None
        assert article.find("h2") is not None, f"記事本文の見出しが欠落しています: {source.name}"

        links = article.find_all("a", string=SOURCE_LINK_LABEL)
        assert [link["href"] for link in links] == [expected_url], f"元記事リンク不一致: {source.name}"
        assert links[0].get("rel") == ["noopener", "noreferrer"], f"rel 属性不正: {source.name}"

        for anchor in article.find_all("a", href=True):
            href = anchor["href"].strip()
            lowered = href.lower()
            assert not lowered.startswith(("javascript:", "data:", "vbscript:", "blob:", "file:"))
            if not lowered.startswith(("http://", "https://", "#", "mailto:")):
                rel_path = href.split("#", 1)[0].split("?", 1)[0]
                if rel_path:
                    resolved = (html_path.parent / rel_path).resolve()
                    target_file = resolved / "index.html" if resolved.is_dir() else resolved
                    assert target_file.is_file(), f"内部リンク切れ: {source.name} -> {href}"

    home = (tmp_path / "site/index.html").read_text(encoding="utf-8")
    assert not BeautifulSoup(home, "html.parser").find("a", string=SOURCE_LINK_LABEL)
