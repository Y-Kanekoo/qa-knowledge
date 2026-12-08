"""下書き検証の終了コードと出力を確認する。"""

from datetime import date
from pathlib import Path

import frontmatter
import pytest

from scripts.validate_drafts import main

ARTICLE_URL = "https://example.com/qa"


@pytest.fixture
def draft_root(tmp_path: Path) -> Path:
    (tmp_path / "drafts").mkdir()
    (tmp_path / "entries").mkdir()
    return tmp_path


@pytest.fixture
def draft_metadata(sample_entry_meta: dict[str, str | date | list[str]]) -> dict[str, str | date | list[str]]:
    return dict(
        sample_entry_meta,
        status="draft",
        url=ARTICLE_URL,
        published_at="",
        content_type="",
        qa_domains=[],
        tags=[],
    )


def _write_entry(path: Path, metadata: dict[str, str | date | list[str]]) -> None:
    path.write_text(frontmatter.dumps(frontmatter.Post("本文", **metadata)), encoding="utf-8")


def test_valid_draft_with_empty_publication_date(
    draft_root: Path, draft_metadata: dict[str, str | date | list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    _write_entry(draft_root / "drafts/article.md", draft_metadata)

    assert main(draft_root) == 0
    assert capsys.readouterr().out == "✓ 1件の下書きを検証しました（公開記事には含めません）。\n"


@pytest.mark.parametrize(
    ("url", "error"),
    [
        pytest.param(None, "必須フィールド 'url' がありません", id="missing-url"),
        pytest.param(
            "http://example.com/qa",
            "'url' は https:// で始まる必要があります: http://example.com/qa",
            id="invalid-url",
        ),
    ],
)
def test_invalid_draft_reports_error(
    draft_root: Path,
    draft_metadata: dict[str, str | date | list[str]],
    capsys: pytest.CaptureFixture[str],
    url: str | None,
    error: str,
) -> None:
    if url is None:
        del draft_metadata["url"]
    else:
        draft_metadata["url"] = url
    _write_entry(draft_root / "drafts/article.md", draft_metadata)

    assert main(draft_root) == 1
    assert capsys.readouterr().out == f"[ERROR] drafts/article.md: {error}\n"


@pytest.mark.parametrize("duplicate_dir", ["drafts", "entries"])
@pytest.mark.parametrize(
    "duplicate_url",
    [
        pytest.param(ARTICLE_URL, id="exact-url"),
        pytest.param("https://www.example.com/qa/?utm_source=test", id="normalized-url"),
    ],
)
def test_duplicate_urls_report_both_files(
    draft_root: Path,
    draft_metadata: dict[str, str | date | list[str]],
    sample_entry_meta: dict[str, str | date | list[str]],
    capsys: pytest.CaptureFixture[str],
    duplicate_dir: str,
    duplicate_url: str,
) -> None:
    _write_entry(draft_root / "drafts/article.md", draft_metadata)
    duplicate_metadata = draft_metadata if duplicate_dir == "drafts" else sample_entry_meta
    _write_entry(draft_root / duplicate_dir / "duplicate.md", dict(duplicate_metadata, url=duplicate_url))

    assert main(draft_root) == 1
    error = f"URL が重複しています: {ARTICLE_URL} (重複ファイル: article.md, duplicate.md)"
    assert capsys.readouterr().out.splitlines() == [
        f"[ERROR] drafts/article.md: {error}",
        f"[ERROR] {duplicate_dir}/duplicate.md: {error}",
    ]
