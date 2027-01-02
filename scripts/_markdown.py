"""外部由来の文字列を Markdown・YAML へ安全に埋め込む共通モジュール（標準ライブラリのみ）。"""

import re

_CONTROL_RUN = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
# PyYAML が読み込めない文字（サロゲート・非文字）。
_YAML_UNREADABLE = re.compile("[\ud800-\udfff\ufffe\uffff]")
_MARKDOWN_SPECIAL = re.compile(r"([\\`|\[\]])")
_MENTION = re.compile(r"@(?=[A-Za-z0-9_-])")
_URL_UNSAFE = re.compile(r"""[ ()<>"'\\|]""")


def collapse_control_whitespace(text: object) -> str:
    """改行・タブ・制御文字の連続を空白1つにまとめ、前後の空白を除く。"""
    return _CONTROL_RUN.sub(" ", str(text)).strip()


def sanitize_plain_title(text: object) -> str:
    """外部由来の題名を、YAML で必ず読み戻せる1行の文字列にする。"""
    return collapse_control_whitespace(_YAML_UNREADABLE.sub("", str(text)))


def escape_markdown_cell(text: object) -> str:
    """Markdown の表のセル・見出し・リスト項目へ埋め込む文字列をエスケープする。

    バックスラッシュ自身も同じ置換で処理する。処理しないと `\\]` や `\\|` の直前に
    置かれたバックスラッシュが、こちらのエスケープを打ち消してしまう。
    """
    escaped = _MARKDOWN_SPECIAL.sub(r"\\\1", collapse_control_whitespace(text))
    return escaped.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_markdown_link_text(text: object) -> str:
    """Markdown リンクの表示文字列をエスケープする。"""
    return escape_markdown_cell(text)


def truncate_and_escape_markdown_cell(text: object, max_length: int) -> str:
    """切り詰めてからエスケープする。逆順だと末尾に単独のバックスラッシュが残り得る。"""
    return escape_markdown_cell(collapse_control_whitespace(text)[:max_length])


def neutralize_mentions(text: str) -> str:
    """GitHub の @メンション通知が飛ばないよう、@ の直後にゼロ幅スペースを挟む。"""
    return _MENTION.sub("@\u200b", text)


def escape_issue_markdown_cell(text: object) -> str:
    """GitHub Issue の表へ埋め込む文字列をエスケープし、メンションを無効にする。"""
    return neutralize_mentions(escape_markdown_cell(text))


def safe_markdown_url(url: str) -> str:
    """Markdown のリンク先や区切り文字を壊す文字をパーセントエンコードする。"""
    return _URL_UNSAFE.sub(lambda match: f"%{ord(match.group()):02X}", url)
