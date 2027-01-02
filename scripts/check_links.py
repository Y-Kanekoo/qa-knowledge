#!/usr/bin/env python3
"""entries/ ディレクトリ内の .md ファイルのURL死活確認スクリプト。

各エントリの frontmatter にある url フィールドに対して HTTP リクエストを送り、
リンク切れを検出する。
"""

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import frontmatter
import requests

try:
    from scripts._http import DeadlineExceededError, create_session, request_following_redirects
    from scripts._markdown import collapse_control_whitespace, escape_issue_markdown_cell, safe_markdown_url
    from scripts._safe_logging import redact_credentials
    from scripts._url import is_safe_http_url
except ImportError:
    from _http import DeadlineExceededError, create_session, request_following_redirects
    from _markdown import collapse_control_whitespace, escape_issue_markdown_cell, safe_markdown_url
    from _safe_logging import redact_credentials
    from _url import is_safe_http_url

# モジュールレベルのロガー
logger = logging.getLogger(__name__)

# 定数
ENTRIES_DIR = Path(__file__).resolve().parent.parent / "entries"
USER_AGENT = "qa-knowledge-link-checker/1.0"
TIMEOUT_SECONDS = 10  # 死活確認（HEAD/GET）のため短めに設定
# 1件あたりの合計時間の上限（再試行・リダイレクト・GETへの切り替えを含む）。
# 全体の最長は「件数 / MAX_WORKERS × この値」。111件なら 23巡 × 45秒 = 約17分。
TOTAL_TIMEOUT_SECONDS = 45
MAX_WORKERS = 5

# モジュールレベルの共通セッション
_session = create_session(timeout=TIMEOUT_SECONDS)


def load_entries() -> list[dict]:
    """entries/ ディレクトリから対象の .md ファイルを読み込み、URLリストを返す。

    _template.md と deprecated: true のエントリはスキップする。
    """
    entries = []
    for md_path in sorted(ENTRIES_DIR.glob("*.md")):
        # テンプレートファイルはスキップ
        if md_path.name == "_template.md":
            continue

        post = frontmatter.load(md_path)
        metadata = post.metadata

        # deprecated なエントリはスキップ
        if metadata.get("deprecated", False):
            continue

        url = metadata.get("url", "")
        if not url:
            continue

        entries.append(
            {
                "filename": md_path.name,
                "url": url,
            }
        )

    return entries


def check_url(entry: dict) -> dict:
    """指定されたエントリのURLにリクエストを送り、結果を返す。

    HEAD リクエストを試み、405等で失敗した場合は GET にフォールバックする。
    """
    filename = entry["filename"]
    url = entry["url"]
    if not is_safe_http_url(url):
        return {
            "filename": filename,
            "url": str(url),
            "success": False,
            "status": "URLが不正です",
        }

    request_options = {
        "headers": {"User-Agent": USER_AGENT},
        "timeout": TIMEOUT_SECONDS,
        "deadline": time.monotonic() + TOTAL_TIMEOUT_SECONDS,
    }

    try:
        # まず HEAD リクエストを試行
        response = request_following_redirects(_session.head, url, **request_options)
        try:
            # HEAD が 405 (Method Not Allowed) 等で失敗した場合は GET にフォールバック
            if response.status_code == 405:
                response.close()
                response = request_following_redirects(_session.get, url, **request_options)

            success = 200 <= response.status_code <= 399
            # reason は相手サーバーが決める文字列なので、制御文字を端末やログへ渡さない
            status_text = collapse_control_whitespace(f"{response.status_code} {response.reason}")
        finally:
            # 判定に必要なのはステータスだけなので、本文は読まない
            response.close()

        return {
            "filename": filename,
            "url": url,
            "success": success,
            "status": status_text,
        }

    except requests.exceptions.RequestException as e:
        # タイムアウト・接続エラー等の個別ハンドリング
        if isinstance(e, DeadlineExceededError):
            status = f"タイムアウト（全体{TOTAL_TIMEOUT_SECONDS}秒）"
        elif isinstance(e, requests.exceptions.Timeout):
            status = f"タイムアウト（{TIMEOUT_SECONDS}秒）"
        elif isinstance(e, requests.exceptions.ConnectionError):
            status = "接続エラー"
        else:
            # 例外の本文には、リダイレクト先のURLや認証情報が含まれ得る
            status = f"リクエストエラー: {type(e).__name__}"

        return {
            "filename": filename,
            "url": url,
            "success": False,
            "status": status,
        }


def run_checks(entries: list[dict]) -> list[dict]:
    """全エントリのURLチェックを並列実行する。"""
    results = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_entry = {executor.submit(check_url, entry): entry for entry in entries}

        for future in as_completed(future_to_entry):
            results.append(future.result())

    # ファイル名順にソートして返す
    results.sort(key=lambda r: r["filename"])
    return results


def print_normal_output(results: list[dict]) -> None:
    """通常モードの出力を表示する。"""
    total = len(results)
    success_count = sum(1 for r in results if r["success"])
    fail_count = total - success_count

    for result in results:
        mark = "✓" if result["success"] else "✗"
        print(f"{mark} {result['filename']} - {result['status']}")

    print()
    print(f"結果: {total}件中 {success_count}件成功、{fail_count}件失敗")


def print_github_output(results: list[dict]) -> None:
    """GitHub Actions 向けのマシン可読形式で失敗エントリを出力する。

    出力はそのまま Issue の本文になるため、相手サーバーが決められる値（reason など）を無害化する。
    """
    for result in results:
        if not result["success"]:
            filename = escape_issue_markdown_cell(result["filename"])
            status = escape_issue_markdown_cell(redact_credentials(result["status"]))
            url = redact_credentials(result["url"])
            if is_safe_http_url(url):
                # ゼロ幅スペースを挟むとリンクが壊れるため、URL中の @ はエンコードする
                url = safe_markdown_url(url).replace("@", "%40")
            else:
                url = escape_issue_markdown_cell(url)
            print(f"{filename}|{status}|{url}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="entries/ 内の .md ファイルのURL死活確認",
    )
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="GitHub Actions 向けのマシン可読形式で出力する",
    )
    args = parser.parse_args()

    # ロギングの設定
    logging.basicConfig(
        level=logging.INFO,
        format="[%(levelname)s] %(message)s",
        stream=sys.stderr,
    )

    # エントリ読み込み
    entries = load_entries()

    if not entries:
        logger.info("チェック対象のエントリが見つかりませんでした。")
        sys.exit(0)

    logger.info("URLチェック開始: %d件", len(entries))

    # URLチェック実行
    results = run_checks(entries)

    # 結果出力
    if args.github_output:
        print_github_output(results)
    else:
        print_normal_output(results)

    # 失敗があれば exit code 1
    has_failures = any(not r["success"] for r in results)
    sys.exit(1 if has_failures else 0)


if __name__ == "__main__":
    main()
