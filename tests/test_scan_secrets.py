"""秘密情報スキャンの走査範囲、検出結果、終了コードを確認する。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.scan_secrets import candidate_files, main, scan

DUMMY_API_KEY = "sk-" + "synthetic_dummy_key_" * 2 + "invalid"


def test_candidate_files_falls_back_to_filtered_walk(tmp_path: Path) -> None:
    ignored_directories = (
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".site-docs",
        "site",
    )
    for directory in ignored_directories:
        excluded = tmp_path / "nested" / directory / "cache.txt"
        excluded.parent.mkdir(parents=True)
        excluded.write_text(DUMMY_API_KEY, encoding="utf-8")

    (tmp_path / "image.PNG").write_text(DUMMY_API_KEY, encoding="utf-8")
    (tmp_path / "dependencies.lock").write_text(DUMMY_API_KEY, encoding="utf-8")
    included = tmp_path / "nested" / "entry.md"
    included.write_text("スキャン対象", encoding="utf-8")

    with patch("scripts.scan_secrets.subprocess.run", side_effect=subprocess.CalledProcessError(128, "git ls-files")):
        assert candidate_files(tmp_path) == [included]


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("-----BEGIN " + "PRIVATE KEY-----", "秘密鍵"),
        (DUMMY_API_KEY, "OpenAI/Anthropic 形式の API キー"),
        ("https://discord.com/api/webhooks/" + "0/" + "synthetic-fixture-invalid", "Discord Webhook URL"),
    ],
)
def test_scan_reports_only_location_and_kind_and_honors_allow(tmp_path: Path, value: str, kind: str) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text(f"サンプル\n{value}\n{value}  # secret-scan: allow\n", encoding="utf-8")

    assert scan(tmp_path) == [("sample.txt", 2, kind)]


def test_main_returns_zero_when_no_secrets_are_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "sample.txt").write_text("スキャン対象", encoding="utf-8")

    assert main([str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "検出なし" in captured.out
    assert captured.err == ""


def test_main_returns_one_and_does_not_print_secret(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "sample.txt").write_text(DUMMY_API_KEY, encoding="utf-8")

    assert main([str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "sample.txt:1: OpenAI/Anthropic 形式の API キー" in captured.err
    assert DUMMY_API_KEY not in captured.err
