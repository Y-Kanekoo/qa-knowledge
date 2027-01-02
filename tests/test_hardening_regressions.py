"""外部由来の文字列・URL・日付・設定に対する防御の回帰テスト。"""

from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import frontmatter
import markdown
import pytest
import requests
import yaml
from bs4 import BeautifulSoup

from scripts import (
    check_links,
    check_rss,
    collect_articles,
    freshness_check,
    generate_index,
    scaffold,
    scan_secrets,
    score_entries,
    validate_drafts,
    validate_frontmatter,
)
from scripts._markdown import (
    escape_issue_markdown_cell,
    escape_markdown_cell,
    neutralize_mentions,
    safe_markdown_url,
    truncate_and_escape_markdown_cell,
)
from scripts._url import is_safe_http_url, normalize_url
from tests.test_safe_logging import FAKE_WEBHOOK

ROOT = Path(__file__).resolve().parent.parent
# scan_secrets.py の誤検知を避けるため、合成の認証情報は結合して作る。
FAKE_SLACK_WEBHOOK = "https://hooks.slack.com/services/" + "T00000000/B00000000/" + "SyntheticSlackToken99999"
FAKE_USERINFO_URL = "https://user:" + "synthetic-pass@example.com/x"

XSS_TITLES = [
    "x](javascript:alert(1))",
    r"x\](javascript:alert(1))",
    r"x\\](javascript:alert(1))",
    "a | b",
    r"a \| b",
    "trailing \\",
    "`code` | `b`",
    "`unclosed",
    "line1\nline2\r\n## heading",
    "a\u2028b\u2029c\x85d",
    "<img src=x onerror=alert(1)>",
    "</title><script>alert(1)</script>",
    "</a><svg/onload=alert(1)>",
    "![x](data:text/html,1)",
    "[a][b]",
    "&lt;b&gt; &amp; &",
]


# ---------- Markdown（P1-1 / P2-11 / G1） ----------


def render_row(cell: str) -> BeautifulSoup:
    """題名と同じ位置（表の中のリンク）へ埋め込み、MkDocs と同じ変換器で描画する。"""
    table = f"| A | B |\n|---|---|\n| [{cell}](../entries/a.md) | {cell} |\n"
    return BeautifulSoup(markdown.markdown(table, extensions=["tables", "toc", "fenced_code"]), "html.parser")


def assert_inert(cell: str, expected_text: str) -> None:
    html = render_row(cell)
    assert len(html.select("tbody td")) == 2
    assert [link["href"] for link in html.find_all("a")] == ["../entries/a.md"]
    assert html.find(["img", "script", "svg", "h1", "h2", "code"]) is None
    assert html.find("a").get_text() == expected_text


@pytest.mark.parametrize("title", XSS_TITLES)
def test_題名が表のセルやリンクを壊さず元の文字のまま表示される(title: str):
    expected = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", title).strip()
    assert_inert(escape_markdown_cell(title), expected)


def test_記号を無作為に並べた題名でもセルやリンクを壊さない():
    generator = random.Random(20270102)
    for _ in range(1500):
        text = "".join(generator.choices(r"\`|[]()<>&!#ab ", k=generator.randint(1, 14))).strip()
        if text:
            html = render_row(escape_markdown_cell(text))
            assert len(html.select("tbody td")) == 2, text
            assert [link["href"] for link in html.find_all("a")] == ["../entries/a.md"], text
            assert html.find(["img", "code"]) is None, text


def test_切り詰めてからエスケープする():
    assert truncate_and_escape_markdown_cell("a" * 39 + "|tail", 40) == "a" * 39 + r"\|"
    assert truncate_and_escape_markdown_cell("a" * 40 + "|tail", 40) == "a" * 40


def test_メンションを無効にする():
    assert (
        neutralize_mentions("@alice @org/team a@example.com @ x")
        == "@\u200balice @\u200borg/team a@\u200bexample.com @ x"
    )
    assert escape_issue_markdown_cell("@alice | <b>") == "@\u200balice \\| &lt;b&gt;"


def test_リンク先を壊す文字をエンコードする():
    assert safe_markdown_url("https://example.com/a(b) c'|\\<>\"") == (
        "https://example.com/a%28b%29%20c%27%7C%5C%3C%3E%22"
    )


def test_Issue用の表が外部由来の題名とURLで壊れない():
    articles = [
        {"blog": "B | C", "title": title, "url": "https://example.com/a(b)", "published": "2026-01-01"}
        for title in [*XSS_TITLES, "@alice さんの記事"]
    ]
    articles.append({"blog": "B", "title": "危険なリンク", "url": "javascript:alert(1)", "published": ""})
    output = check_rss.format_markdown(articles)
    html = BeautifulSoup(markdown.markdown(output, extensions=["tables"]), "html.parser")
    rows = html.select("tbody tr")
    assert [len(row.find_all("td")) for row in rows] == [3] * len(articles)
    assert {link["href"] for link in html.find_all("a")} == {"https://example.com/a%28b%29"}
    assert html.find(["img", "script", "svg"]) is None
    assert "@alice" not in output
    assert "javascript:alert(1)" not in rows[-1].decode()


def test_鮮度と品質スコアの表が題名で壊れない(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    row = {"filename": "a.md", "title": "a\n| b", "company": r"C\|D", "published_at": "2020-01-01", "elapsed_years": 6}
    assert freshness_check.format_table([row]).splitlines()[2:] == [r"| a.md | a \| b | C\\\|D | 2020-01-01 | 6 |"]

    post = frontmatter.Post("本文", title="a" * 39 + "|b", company="C|D", industry="x|y")
    (tmp_path / "a.md").write_text(frontmatter.dumps(post), encoding="utf-8")
    monkeypatch.setattr(score_entries, "ENTRIES_DIR", tmp_path)
    monkeypatch.setattr("sys.argv", ["score_entries.py", "--detail"])
    score_entries.main()
    output = capsys.readouterr().out
    assert rf"| C\|D | {'a' * 39}\| | a.md |" in output
    assert r"industry: x\|y" in output


# ---------- 公開サイト（P1-1 / G2） ----------


@pytest.fixture(scope="module")
def built_site(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[str]]:
    """攻撃的な題名の記事から索引を作り、実際の設定で mkdocs build --strict を行う。"""
    root = tmp_path_factory.mktemp("site")
    shutil.copytree(ROOT / "scripts", root / "scripts")
    shutil.copytree(ROOT / "docs", root / "docs")
    shutil.copyfile(ROOT / "mkdocs.yml", root / "mkdocs.yml")
    titles = [*XSS_TITLES, "Testing & Engineering"]
    (root / ".site-docs").mkdir()
    (root / "entries").mkdir()
    for index, title in enumerate(titles):
        post = frontmatter.Post(
            "## 概要\n\n本文\n",
            title=title,
            company="A | B <i>",
            url=f"https://example.com/{index}",
            published_at="2026-01-01",
            content_type="article",
            qa_domains=["test-automation"],
            tags=["unit-testing"],
            language="ja",
            added_at="2026-01-02",
        )
        (root / "entries" / f"entry-{index:02}.md").write_text(frontmatter.dumps(post), encoding="utf-8")
    for command in (["scripts/generate_index.py"], ["-m", "mkdocs", "build", "--strict"]):
        result = subprocess.run([sys.executable, *command], cwd=root, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    return root, titles


def test_攻撃的な題名でも公開サイトに実行可能な要素が出ない(built_site: tuple[Path, list[str]]):
    root, titles = built_site
    pages = sorted((root / "site").rglob("*.html"))
    assert len(pages) > len(titles)
    for page in pages:
        html = BeautifulSoup(page.read_text(encoding="utf-8"), "html.parser")
        assert html.find(attrs={"onerror": True}) is None, page
        assert html.find(attrs={"onload": True}) is None, page
        assert not [script for script in html.find_all("script") if "alert(1)" in script.get_text()], page
        for link in html.find_all("a", href=True):
            assert not link["href"].strip().lower().startswith(("javascript:", "data:", "vbscript:")), page


def test_記事ページの題名は元の文字のまま1回だけエスケープされる(built_site: tuple[Path, list[str]]):
    root, titles = built_site
    for index, title in enumerate(titles):
        source = (root / "site/entries" / f"entry-{index:02}" / "index.html").read_text(encoding="utf-8")
        html = BeautifulSoup(source, "html.parser")
        heading = html.select_one("article h1")
        assert heading is not None
        assert heading.get_text().split() == title.split()
        assert heading.find(True) is None or title.startswith("[") is False
        assert html.title.get_text().split()[: len(title.split())] == title.split()
    assert "Testing &amp; Engineering" in source
    assert "&amp;amp;" not in source


def test_索引の表の列数が題名や会社名で変わらない(built_site: tuple[Path, list[str]]):
    root, titles = built_site
    for name, columns in (("by-company", 4), ("by-domain", 3), ("by-date", 4)):
        html = BeautifulSoup((root / "site/indexes" / name / "index.html").read_text(encoding="utf-8"), "html.parser")
        rows = html.select("article tbody tr")
        assert [len(row.find_all("td")) for row in rows] == [columns] * len(titles), name
    company = (root / "indexes/by-company.md").read_text(encoding="utf-8")
    assert r"## A \| B &lt;i&gt;" in company
    assert "技術記事" in company


def test_コミット済みの索引は再生成しても変わらない(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(generate_index, "INDEXES_DIR", tmp_path / "indexes")
    monkeypatch.setattr(generate_index, "INDEX_MD", tmp_path / "index.md")
    generate_index.main()
    for generated in (tmp_path / "index.md", *(tmp_path / "indexes").glob("*.md")):
        relative = generated.relative_to(tmp_path)
        assert generated.read_bytes() == (ROOT / relative).read_bytes(), relative


def test_同じ日付の記事は入力順によらずファイル名順に並ぶ():
    entries = [
        {"filename": name, "published_at": day, "added_at": day}
        for name, day in (("b.md", "2026-01-01"), ("a.md", "2026-01-01"), ("c.md", "2026-01-02"))
    ]
    for ordering in (entries, entries[::-1]):
        assert [e["filename"] for e in generate_index._newest_first(ordering, "added_at")] == ["c.md", "a.md", "b.md"]


# ---------- URL（P2-9 / DEF-03a） ----------


@pytest.mark.parametrize(
    "url",
    [
        None,
        42,
        "",
        " https://example.com",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/\x7f",
        "https://example.com/\u202e",
        "https://example.com/\u200b",
        "https://example.com/\ud800",
        "https://example.com/\uffff",
        "https://example.com/<b>",
        'https://example.com/"',
        "https://example.com/a\\b",
        "https://example.com/%zz",
        "https://",
        "https:///path",
        "https://www./x",
        "https://example.com./x",
        "https://.example.com",
        "https://a..b",
        "https://-a.com",
        "https://example.com:0/",
        "https://example.com:65536/",
        "https://example.com:x/",
        "https://[::1",
        "https://[zz]/",
        "https://[fe80::1%25en0]/",
        "https://example\u3002com/",
        "https://example\uff0ecom/",
        "https://example\uff61com/",
        "https://" + "a" * 64 + ".com/",
        "https://" + ".".join(["a" * 60] * 5) + "/",
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://example.com/",
        "//example.com/",
        "httpfoo://evil",
        FAKE_USERINFO_URL,
        "https://@example.com/",
    ],
)
def test_安全でないURLを拒否する(url: object):
    assert is_safe_http_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://example.com:8080/a?b=c#d",
        "https://日本語.jp/記事?q=テスト",
        "https://192.0.2.1/",
        "https://[2001:db8::1]:8443/",
        "https://medium.com/@user/post-1",
        "https://example.com/it's(1)",
    ],
)
def test_通常のURLを受け入れる(url: str):
    assert is_safe_http_url(url) is True
    assert is_safe_http_url(url, require_https=True) is url.startswith("https://")


def test_認証情報つきURLは明示したときだけ受け入れる():
    assert is_safe_http_url(FAKE_USERINFO_URL, allow_userinfo=True) is True


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("  https://example.com/a/ ", "https://example.com/a"),
        ("http://example.com:80/a", "https://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("http://example.com:443/a", "https://example.com/a"),
        ("http://example.com:8080/a", "https://example.com:8080/a"),
        ("https://Example.COM/Path", "https://example.com/Path"),
        ("https://www.www.example.com/a", "https://example.com/a"),
        ("http://[2001:db8::1]:8080/feed/", "https://[2001:db8::1]:8080/feed"),
        ("https://example.com/a;session=1", "https://example.com/a"),
        ("https://example.com/a;x/", "https://example.com/a"),
        ("https://example.com/a;b/c;x/;y", "https://example.com/a;b/c"),
        ("https://example.com/?b=2&a=2&a=1&utm_source=x", "https://example.com?a=2&a=1&b=2"),
        ("https://example.com/?b=&a", "https://example.com?a=&b="),
        (FAKE_USERINFO_URL, "https://example.com/x"),
        ("javascript:alert(1)", "javascript:alert(1)"),
        ("https://[::1", "https://[::1"),
        ("https://www./x", "https://www./x"),
    ],
)
def test_URLを正規化する(url: str, expected: str):
    assert normalize_url(url) == expected
    assert normalize_url(expected) == expected


def test_有効なURLは正規化しても有効で結果が変わらない():
    """索引・下書きの重複判定キーになるため、再正規化で変わると翌日の収集が失敗する。"""
    generator = random.Random(20270102)
    hosts = ["example.com", "www.example.com", "www.www.a.jp", "[2001:db8::1]", "192.0.2.1", "日本語.jp", "WWW.B.com"]
    checked = 0
    for _ in range(3000):
        url = (
            generator.choice(["http://", "https://"])
            + generator.choice(hosts)
            + generator.choice(["", ":80", ":443", ":8080"])
            + "".join(generator.choices(["/", "a", "%20", "é", "(", ";x", "//", "."], k=3)).join(["/", ""])
            + "?"
            + "&".join(generator.choices(["a=1", "b", "utm_x=1", "c=%FF", "d=[x]", "a=+", "=", "e=@"], k=3))
        )
        if is_safe_http_url(url):
            checked += 1
            normalized = normalize_url(url)
            assert is_safe_http_url(normalized, require_https=True), url
            assert normalize_url(normalized) == normalized, url
    assert checked > 2000


def test_公開済み記事のURLは正規化で変わらず重複もしない():
    urls = [frontmatter.load(path)["url"] for path in validate_frontmatter.find_entry_files(ROOT / "entries")]
    assert len(urls) >= 110
    assert len({normalize_url(url) for url in urls}) == len(urls)
    assert all(is_safe_http_url(url, require_https=True) for url in urls)


# ---------- RSS の記事単位の隔離（P1-5 / P1-6 / S2 / G5 / G12） ----------


def feed_config(**overrides: object) -> dict:
    return {
        "feeds": [{"name": "Feed", "company": "Example", "url": "https://example.com/feed", **overrides}],
        "keywords": ["testing"],
    }


def check_entries(monkeypatch: pytest.MonkeyPatch, entries: list[object]) -> list[dict]:
    parsed = SimpleNamespace(status=200, version="rss20", bozo=False, entries=entries)
    monkeypatch.setattr(check_rss.feedparser, "parse", Mock(return_value=parsed))
    return check_rss.check_feeds(feed_config(), set(), days_limit=0)


def test_不正な記事が混ざっても残りをすべて下書きに保存できる(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """実際の feedparser で解析した結果を、check_feeds() から collect_articles() まで通す。"""
    items = [
        ("testing ok", "https://example.com/ok", ""),
        ("testing category", "https://example.com/category", "<category></category>"),
        ("", "https://example.com/no-title", "<description>testing</description>"),
        ("testing &#x7F;&#x85; control", "https://example.com/control", ""),
        ("testing\u2028--- separator", "https://example.com/separator", ""),
        ("testing js", "javascript:alert(1)", ""),
        ("testing ipv6", "http://[::1/bad", ""),
        ("testing broken host", "https://www./x", ""),
        ("testing discord", FAKE_WEBHOOK, ""),
        ("testing slack", FAKE_SLACK_WEBHOOK, ""),
        ("testing userinfo", FAKE_USERINFO_URL, ""),
        ("testing token", "https://example.com/q?token=synthetic", ""),
        ("testing bad date", "https://example.com/date", "<pubDate>2026-02-30</pubDate>"),
        ("testing old date", "https://example.com/old", "<pubDate>Mon, 01 Jan 0099 00:00:00 GMT</pubDate>"),
    ]
    xml = "".join(f"<item><title>{title}</title><link>{link}</link>{extra}</item>" for title, link, extra in items)
    parsed = check_rss.feedparser.parse(f'<rss version="2.0"><channel><title>x</title>{xml}</channel></rss>')
    assert len(parsed.entries) == len(items)
    with caplog.at_level(logging.WARNING):
        articles = check_entries(monkeypatch, parsed.entries)

    assert [article["url"].rsplit("/", 1)[-1] for article in articles] == [
        "ok",
        "category",
        "no-title",
        "control",
        "separator",
        "q?token=[REDACTED]",
        "date",
        "old",
    ]
    assert "Feed の不正な記事を 6件 除外しました" in caplog.text
    assert "synthetic" not in caplog.text
    saved = collect_articles.collect_articles(articles, tmp_path)
    assert len(saved) == len(articles)
    for path, article in zip(saved, articles, strict=True):
        assert frontmatter.load(path)["title"] == article["title"]
    assert articles[2]["title"] == "（タイトル不明）"
    assert articles[4]["title"] == "testing --- separator"

    # 翌日に同じフィードを収集しても、保存済みの下書きと衝突しない
    existing = check_rss.load_existing_urls((tmp_path / "drafts",))
    assert check_rss.check_feeds(feed_config(), existing, days_limit=0) == []
    assert collect_articles.collect_articles(articles, tmp_path) == []


def test_壊れた構造の記事だけを除外する(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    good = {"title": "testing", "link": "https://example.com/good"}
    broken = [
        None,
        "text",
        {"title": "testing"},
        {"title": "testing", "link": 42},
        {"title": "testing", "link": "https://example.com/tags", "tags": [None]},
    ]
    with caplog.at_level(logging.WARNING):
        articles = check_entries(monkeypatch, [*broken, good])
    assert [article["url"] for article in articles] == ["https://example.com/good"]
    assert "5件 除外" in caplog.text


@pytest.mark.parametrize("title", ["a\ud800b testing", "testing\ufffe", "\x00testing\x1b[31m", "testing\x85x"])
def test_題名は必ずYAMLで読み戻せる(title: str, monkeypatch: pytest.MonkeyPatch):
    (article,) = check_entries(monkeypatch, [{"title": title, "link": "https://example.com/a"}])
    assert yaml.safe_load(json.dumps(article["title"], ensure_ascii=False)) == article["title"]


def test_環境変数の秘密値を伏せて保存できなくなる記事を出力しない(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """秘密値がホスト名に含まれると `https://[REDACTED]/` になり、後段が全件を破棄する。"""
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-env-secret")
    monkeypatch.setattr("sys.argv", ["check_rss.py", "--format", "json"])
    monkeypatch.setattr(check_rss, "load_feeds_config", feed_config)
    monkeypatch.setattr(check_rss, "load_existing_urls", set)
    base = {"blog": "B", "company": "C", "title": "t", "published": "", "language": "en"}
    articles = [{**base, "url": f"https://{host}/a"} for host in ("synthetic-env-secret.example.com", "example.com")]
    monkeypatch.setattr(check_rss, "check_feeds", lambda *args, **kwargs: articles)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        assert check_rss.main() == 0
    finally:
        root.handlers = handlers
        root.setLevel(level)
    captured = capsys.readouterr()
    assert [article["url"] for article in json.loads(captured.out)] == ["https://example.com/a"]
    assert "1件 除外" in captured.err


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"published": "2026-03-15T01:30:00+09:00"}, "2026-03-14"),
        ({"published": "2026-03-14T23:30:00-05:00"}, "2026-03-15"),
        ({"published": "2026-03-15T00:30:00"}, "2026-03-15"),
        ({"published": "2026-03-15T00:30:00Z"}, "2026-03-15"),
        ({"published": "Sun, 15 Mar 2026 01:30:00 +0900"}, "2026-03-14"),
        ({"published": "Sun, 15 Mar 2026 00:30:00 -0000"}, "2026-03-15"),
        ({"published": "公開日 2026-03-15"}, "2026-03-15"),
        ({"published": "2026-02-30"}, ""),
        ({"published": "12026-02-031"}, ""),
        ({"published": "2026-99-99T00:00:00Z"}, ""),
        ({"published": "0001-01-01T00:00:00+09:00"}, "0001-01-01"),
        ({"published": "not a date", "updated": "2026-03-15"}, "2026-03-15"),
        ({"published": None}, ""),
        ({"published": 20260315}, ""),
        ({"published_parsed": (99, 1, 1, 0, 0, 0)}, "0099-01-01"),
        ({"published_parsed": (2026, 2, 30, 0, 0, 0), "published": "2026-03-01"}, "2026-03-01"),
    ],
)
def test_公開日をUTCの実在する日付にする(entry: dict, expected: str, monkeypatch: pytest.MonkeyPatch):
    for timezone in ("UTC", "Asia/Tokyo", "America/Los_Angeles"):
        monkeypatch.setenv("TZ", timezone)
        check_rss.time.tzset()
        assert check_rss.parse_published_date(entry) == expected
    monkeypatch.undo()
    check_rss.time.tzset()


# ---------- 設定・通知（P1-3 / P2-13 / DEF-02b） ----------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": None}, "'name' が未設定です"),
        ({"company": "  "}, "'company' は空でない文字列"),
        ({"name": ["x"]}, "'name' は空でない文字列"),
        ({"url": 42}, "'url' は空でない文字列"),
        ({"url": "httpfoo://evil"}, "url が不正です"),
        ({"url": "https://"}, "url が不正です"),
        ({"url": "http.xml"}, "url が不正です"),
        ({"url": "https://user:" + "synthetic-pass@example.com:bad/"}, "url が不正です"),
        ({"language": ["en"]}, "language は"),
        ({"skip_keyword_filter": "yes"}, "skip_keyword_filter は真偽値"),
    ],
)
def test_フィード設定の型とURLを通信前に検証する(overrides: dict, message: str):
    errors = check_rss.validate_feeds_config(feed_config(**overrides))
    assert len(errors) == 1
    assert message in errors[0]
    assert "synthetic-pass" not in errors[0]


def test_フィード設定の要素とキーワードの型を検証する():
    assert check_rss.validate_feeds_config({"feeds": ["x"], "keywords": ["a", "", None, 1]}) == [
        "feeds[0]: マッピング形式で定義してください",
        "keywords[1]: 空でない文字列で指定してください",
        "keywords[2]: 空でない文字列で指定してください",
        "keywords[3]: 空でない文字列で指定してください",
    ]
    assert check_rss.validate_feeds_config(feed_config(url=FAKE_USERINFO_URL)) == []
    assert check_rss.validate_feeds_config(check_rss.load_feeds_config()) == []


def test_Discord通知は秘匿化してから上限で切り詰め不正なURLを載せない(monkeypatch: pytest.MonkeyPatch):
    post = Mock(return_value=Mock(raise_for_status=Mock()))
    monkeypatch.setattr(requests, "post", post)
    base = {"blog": "b" * 2000, "company": "c" * 2000, "published": ""}
    articles = [
        {**base, "title": "x" * 200 + FAKE_WEBHOOK, "url": "https://example.com/a"},
        {**base, "title": "t" * 300, "url": "javascript:alert(1)"},
    ]
    assert check_rss.send_discord_notification("https://example.com/hook", articles) is True
    first, second = json.loads(post.call_args.kwargs["data"])["embeds"]
    assert first["title"] == "x" * 200 + "[REDACTED_WEBHOOK]"
    assert first["url"] == "https://example.com/a"
    assert len(second["title"]) == 256
    assert "url" not in second
    assert [len(field["value"]) for field in second["fields"]] == [1024, 1024, 2]


# ---------- 検証（DEF-01b / DEF-03b） ----------


def valid_metadata(**overrides: object) -> dict:
    return {
        "title": "t",
        "company": "c",
        "url": "https://example.com/a",
        "published_at": "2026-01-01",
        "content_type": "blog",
        "qa_domains": ["ci-cd"],
        "tags": ["unit-testing"],
        "language": "ja",
        "added_at": "2026-01-01",
        **overrides,
    }


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"url": "https://"}, "'url'"),
        ({"url": "https://www./x"}, "'url'"),
        ({"url": FAKE_USERINFO_URL}, "'url'"),
        ({"url": "https://example.com/<b>"}, "'url'"),
        ({"url": "https://example.com/a\n"}, "'url'"),
        ({"video_url": "javascript:alert(1)"}, "'video_url'"),
        ({"slide_url": "http://example.com/"}, "'slide_url'"),
        ({"slide_url": 42}, "'slide_url'"),
        ({"published_at": "2026-01-01\n"}, "'published_at'"),
        ({"published_at": "２０２６-01-01"}, "'published_at'"),
        ({"added_at": "2026-02-30"}, "'added_at'"),
        ({"tags": ["unit-testing\n"]}, "'tags'"),
    ],
)
def test_記事の不正な値を検出する(overrides: dict, field: str):
    (error,) = validate_frontmatter.validate_metadata(valid_metadata(**overrides))
    assert error.startswith(field)
    assert "synthetic-pass" not in error


def test_任意URLは空なら検証しない():
    for value in ("", None, "https://example.com/v"):
        assert validate_frontmatter.validate_metadata(valid_metadata(video_url=value, slide_url=value)) == []


def write_entry(path: Path, **overrides: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.dumps(frontmatter.Post("本文", **valid_metadata(**overrides))), encoding="utf-8")
    return path


def test_形式の誤りとURL重複が両方あれば両方を報告する(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    write_entry(tmp_path / "entries/a.md")
    write_entry(tmp_path / "entries/b.md", title="")
    monkeypatch.setattr(generate_index, "ENTRIES_DIR", tmp_path / "entries")
    with pytest.raises(ValueError) as error:
        generate_index.load_entries()
    assert "'title' は空でない文字列" in str(error.value)
    assert str(error.value).count("URL が重複しています") == 2

    write_entry(tmp_path / "drafts/c.md", status="draft", title="")
    assert validate_drafts.main(tmp_path) == 1
    draft_lines = [line for line in capsys.readouterr().out.splitlines() if "drafts/c.md" in line]
    assert len(draft_lines) == 2


def test_entries外のファイルを指定しても重複を検出し異常終了しない(tmp_path: Path):
    url = frontmatter.load(validate_frontmatter.find_entry_files(ROOT / "entries")[0])["url"]
    path = write_entry(tmp_path / "new.md", url=url)
    command = [sys.executable, "scripts/validate_frontmatter.py", str(path)]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 1
    assert "URL が重複しています" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("ref", ["", "-h", "--output=/tmp/x"])
def test_オプションに見えるGitのrefを拒否する(ref: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: pytest.fail("git を実行した"))
    with pytest.raises(ValueError, match="Git ref"):
        collect_articles.restore_pending_drafts(ref, tmp_path)


@pytest.mark.parametrize("url", ["https://", "https://www./x", "javascript:alert(1)", FAKE_USERINFO_URL])
def test_収集は不正なURLを1件も書き込まずに拒否する(url: str, tmp_path: Path):
    article = {"title": "t", "company": "c", "published": "", "language": "en", "url": "https://example.com/a"}
    with pytest.raises(ValueError, match="URL"):
        collect_articles.collect_articles([article, {**article, "url": url}], tmp_path)
    assert not (tmp_path / "drafts").exists()


# ---------- 骨格生成（DEF-04 / P2-2） ----------


@pytest.mark.parametrize(
    ("raw", "content_type", "expected"),
    [
        ("テスト品質".encode("shift_jis") * 20, "text/html", "テスト品質" * 20),
        ("テスト品質".encode("euc_jp"), "text/html; charset=EUC-JP", "テスト品質"),
        ("テスト品質".encode(), "text/html", "テスト品質"),
        (b"Bad\xffUTF8", "text/html; charset=utf-8", "Bad\ufffdUTF8"),
        ("テスト".encode(), "text/html; charset=no-such-charset", "テスト"),
        ("テスト".encode(), "text/html; charset=zlib", "テスト"),
        ("テスト".encode(), "text/html; charset=punycode", "テスト"),
    ],
)
def test_文字コードの指定がない場合や不正な場合も復号できる(raw: bytes, content_type: str, expected: str):
    response = SimpleNamespace(headers={"Content-Type": content_type})
    assert scaffold._decode_html_bytes(raw, response) == expected


def test_どの文字コードでもない本文で例外にしない():
    response = SimpleNamespace(headers={})
    assert isinstance(scaffold._decode_html_bytes(bytes(range(256)) * 4, response), str)


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<meta name="date" content="2026-99-99">', ""),
        ('<meta name="datePublished" content="2026-02-30"><meta name="date" content="2026-03-01">', "2026-03-01"),
        (
            '<script type="application/ld+json">'
            '{"@graph": ["x", {"@graph": [{"datePublished": "2026-03-01"}]}]}</script>',
            "2026-03-01",
        ),
        ('<script type="application/ld+json">["text", {"dateCreated": "2026-03-01"}]</script>', "2026-03-01"),
        ('<script type="application/ld+json">' + "[" * 100_000 + "</script>", ""),
    ],
)
def test_実在する公開日だけを抽出しgraphもたどる(html: str, expected: str):
    assert scaffold.extract_published_at(BeautifulSoup(html, "html.parser")) == expected


def test_骨格のファイル名と日付と題名(monkeypatch: pytest.MonkeyPatch):
    assert Path(scaffold.generate_output_path("株式会社", "Testing", "drafts")).name == "testing.md"
    assert Path(scaffold.generate_output_path("Example", "Testing", "drafts")).name == "example-testing.md"
    soup = BeautifulSoup("<title>a\x7fb\nc</title>", "html.parser")
    assert scaffold.extract_title(soup) == "a b c"

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return datetime(2026, 1, 1, 23, 0, tzinfo=UTC)

    monkeypatch.setattr(scaffold, "datetime", FixedDatetime)
    content = scaffold.format_output("t", "https://example.com/", "", "ja", "c")
    assert frontmatter.loads(content)["added_at"] in ("2026-01-01", date(2026, 1, 1))


@pytest.mark.parametrize("url", ["file:///etc/passwd", "/etc/passwd", FAKE_USERINFO_URL])
def test_骨格生成は不正なURLへ接続せず認証情報も記録しない(
    url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(scaffold, "_session", Mock(get=Mock(side_effect=AssertionError("接続した"))))
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit):
        scaffold.fetch_html(url)
    assert "synthetic-pass" not in caplog.text


# ---------- リンク確認の出力・秘密情報スキャン（DEF-05 / P2-3） ----------


def test_リンク確認の出力はIssueを壊さず認証情報も出さない(capsys: pytest.CaptureFixture[str]):
    results = [
        {"filename": "a.md", "url": "https://medium.com/@user/a(b)", "success": False, "status": "404 @alice |\n# x"},
        {"filename": "b.md", "url": FAKE_USERINFO_URL, "success": False, "status": "URLが不正です"},
        {"filename": "c.md", "url": "https://example.com/", "success": True, "status": "200 OK"},
    ]
    check_links.print_github_output(results)
    first, second = capsys.readouterr().out.splitlines()
    assert first == "a.md|404 @\u200balice \\| # x|https://medium.com/%40user/a%28b%29"
    assert second.startswith("b.md|URLが不正です|")
    assert "synthetic-pass" not in second


def test_リンク確認は不正なURLへ接続せず例外の本文も出さない(monkeypatch: pytest.MonkeyPatch):
    session = Mock(head=Mock(side_effect=requests.exceptions.InvalidURL(FAKE_USERINFO_URL)))
    monkeypatch.setattr(check_links, "_session", session)
    for url in (FAKE_USERINFO_URL, "file:///etc/passwd", 42):
        result = check_links.check_url({"filename": "a.md", "url": url})
        assert (result["success"], result["status"]) == (False, "URLが不正です")
    session.head.assert_not_called()
    result = check_links.check_url({"filename": "a.md", "url": "https://example.com/"})
    assert result["status"] == "リクエストエラー: InvalidURL"


def test_リンク確認は受け取った応答をすべて閉じる(monkeypatch: pytest.MonkeyPatch):
    head = Mock(status_code=405, headers={}, reason="x")
    final = Mock(status_code=200, headers={}, reason="OK\x1b[31m")
    monkeypatch.setattr(check_links, "_session", Mock(head=Mock(return_value=head), get=Mock(return_value=final)))
    result = check_links.check_url({"filename": "a.md", "url": "https://example.com/"})
    assert result["status"] == "200 OK [31m"
    head.close.assert_called()
    final.close.assert_called()
    for call in (check_links._session.head.call_args, check_links._session.get.call_args):
        assert call.kwargs["stream"] is True
        assert call.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("use_git", [True, False])
def test_シンボリックリンクの先を走査しない(use_git: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    outside = tmp_path / "outside.txt"
    outside.write_text(FAKE_WEBHOOK, encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "link.txt").symlink_to(outside)
    (root / "real.txt").write_text(FAKE_WEBHOOK, encoding="utf-8")
    if use_git:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        assert root / "link.txt" in scan_secrets.candidate_files(root)
    else:
        monkeypatch.setattr(scan_secrets.subprocess, "run", Mock(side_effect=OSError))
        assert scan_secrets.candidate_files(root) == [root / "real.txt"]
    assert scan_secrets.scan(root) == [("real.txt", 1, "Discord Webhook URL")]


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (FAKE_WEBHOOK.replace("/api/", "/api/v10/"), "Discord Webhook URL"),
        (FAKE_WEBHOOK.replace("https://", "http://"), "Discord Webhook URL"),
        (FAKE_SLACK_WEBHOOK.replace("https://", "http://"), "Slack Webhook URL"),
    ],
)
def test_バージョンつきやhttpのWebhookも検出する(url: str, kind: str, tmp_path: Path):
    (tmp_path / "a.txt").write_text(url, encoding="utf-8")
    assert [finding[2] for finding in scan_secrets.scan(tmp_path)] == [kind]


# ---------- リポジトリの不変条件 ----------


def test_ループバック許可の環境変数をワークフローで使わない():
    """G7: 本番でこの変数を設定すると、SSRF対策に穴が開く。"""
    workflows = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    assert len(workflows) >= 7
    for path in workflows:
        assert "QA_KNOWLEDGE_ALLOW_LOOPBACK" not in path.read_text(encoding="utf-8"), path.name


@pytest.mark.parametrize(
    ("script", "missing"),
    [
        # generate-index.yml / validate.yml は python-frontmatter と pyyaml だけを入れる
        ("generate_index", ("requests", "urllib3", "certifi", "feedparser", "bs4")),
        ("validate_drafts", ("requests", "urllib3", "certifi", "feedparser", "bs4")),
        ("check_links", ("feedparser", "bs4")),
        ("check_rss", ("bs4",)),
    ],
)
def test_ワークフローが入れない依存なしでも読み込める(script: str, missing: tuple[str, ...]):
    code = f"import sys; sys.modules.update(dict.fromkeys({missing!r})); import {script}"
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "scripts", capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
