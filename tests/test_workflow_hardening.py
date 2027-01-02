"""GitHub Actions の安全設定を、外部通信なしで検証する。

run の挙動は、ワークフローから取り出した本物のスクリプトを bash で実行して確かめる。
"""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from scripts import _http, check_links

ROOT = Path(__file__).resolve().parent.parent
TEXTS = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))}
WORKFLOWS = {name: yaml.safe_load(text) for name, text in TEXTS.items()}
JOBS = {(name, job_id): job for name, workflow in WORKFLOWS.items() for job_id, job in workflow["jobs"].items()}

# ジョブを追加・変更したときは、必要な権限を確認してからこの表も更新する。
EXPECTED_PERMISSIONS = {
    ("check-links.yml", "check-links"): {"contents": "read", "issues": "write"},
    ("check-rss.yml", "check-rss"): {"contents": "read", "issues": "write"},
    ("ci.yml", "quality"): {"contents": "read"},
    ("collect-articles.yml", "collect"): {"contents": "write", "pull-requests": "write"},
    # configure-pages を使わず、アップロードは実行環境のトークンで行うため、pages 権限は要らない。
    ("deploy-docs.yml", "build"): {"contents": "read"},
    ("deploy-docs.yml", "deploy"): {"pages": "write", "id-token": "write"},
    ("generate-index.yml", "generate"): {"contents": "write", "issues": "write"},
    ("validate.yml", "validate"): {"contents": "read", "issues": "write"},
}


def values_of(node, key):
    """入れ子の深さや書き方によらず、指定したキーの文字列をすべて返す。"""
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key and isinstance(value, str):
                yield value
            yield from values_of(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from values_of(item, key)


def run_script(root, script, **env):
    """GitHub Actions の既定（shell の指定なし）と同じ bash -e で実行する。"""
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=root,
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(root / "bin"), str(Path(sys.executable).parent), os.environ["PATH"]]),
            "PYTHONUTF8": "1",
            "NO_PROXY": "127.0.0.1",
            **env,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


# --- 全ワークフロー共通 ---


def test_every_job_declares_least_privilege_permissions():
    """省略するとリポジトリの既定値になるため、ジョブごとの明示を必須にする。"""
    assert {key: job.get("permissions") for key, job in JOBS.items()} == EXPECTED_PERMISSIONS
    for name, workflow in WORKFLOWS.items():
        assert not workflow.get("permissions"), name


def test_only_pushing_jobs_keep_checkout_credentials():
    checkouts = [
        (key, step)
        for key, job in JOBS.items()
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert {key for key, _ in checkouts} == set(JOBS) - {("deploy-docs.yml", "deploy")}
    for key, step in checkouts:
        keeps_credentials = step.get("with", {}).get("persist-credentials", True)
        assert keeps_credentials is (EXPECTED_PERMISSIONS[key]["contents"] == "write"), key


def test_run_blocks_never_expand_expressions():
    for name, workflow in WORKFLOWS.items():
        for script in values_of(workflow, "run"):
            assert "${{" not in script, (name, script)


def test_actions_are_pinned_to_commit_sha():
    """Dependabot の更新を妨げないよう、値ではなく「40桁のSHA + 版のコメント」の形を全箇所で確かめる。"""
    for name, text in TEXTS.items():
        written = re.findall(r"^[ -]*uses: (.+)$", text, flags=re.MULTILINE)
        for reference in written:
            assert re.fullmatch(r"[\w-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", reference), (name, reference)
        # 別の書き方をした uses が、上の検索から漏れていないことを確かめる。
        assert [reference.split(" #")[0] for reference in written] == list(values_of(WORKFLOWS[name], "uses")), name


def test_loopback_escape_hatch_is_never_enabled():
    """G7: 本番で設定すると、SSRF対策に穴が開く。"""
    for name, text in TEXTS.items():
        assert "QA_KNOWLEDGE_ALLOW_LOOPBACK" not in text, name


def test_dependencies_are_installed_from_pinned_requirements():
    """G9: pip install から始まる形は、既存テストがインストールの手順を見分けるためにも使う。"""
    for key, job in JOBS.items():
        installs = [step["run"] for step in job["steps"] if "pip" in step.get("run", "")]
        assert len(installs) == any(step.get("uses", "").startswith("actions/setup-python@") for step in job["steps"])
        for script in installs:
            assert re.fullmatch(r"pip install -r requirements\.txt( [\w-]+==[\d.]+)*", script), (key, script)


def test_index_generation_is_serialized():
    assert WORKFLOWS["generate-index.yml"]["concurrency"] == {"group": "generate-index", "cancel-in-progress": False}


# --- 実行時間の上限 ---


def test_every_job_has_timeout():
    for key, job in JOBS.items():
        timeout = job.get("timeout-minutes")
        assert type(timeout) is int and 0 < timeout <= 40, key


def test_timeouts_cover_worst_case_of_network_jobs():
    """記事やフィードが増えて時間が足りなくなる前に、上限の見直しを促す。"""
    setup = 1.5
    # 1件あたりの上限がない版では、(接続10秒 + 応答10秒) × 4回 + 再試行の待機3秒。
    seconds_per_url = getattr(check_links, "TOTAL_TIMEOUT_SECONDS", 83)
    rounds = math.ceil(len(check_links.load_entries()) / check_links.MAX_WORKERS)
    assert rounds > 0
    assert setup + rounds * seconds_per_url / 60 <= JOBS["check-links.yml", "check-links"]["timeout-minutes"]

    feeds = yaml.safe_load((ROOT / "feeds.yml").read_text(encoding="utf-8"))["feeds"]
    assert feeds
    following_steps = 2
    required = setup + len(feeds) * getattr(_http, "FEED_TOTAL_TIMEOUT", 30) / 60 + following_steps
    assert required <= JOBS["check-rss.yml", "check-rss"]["timeout-minutes"]
    assert required <= JOBS["collect-articles.yml", "collect"]["timeout-minutes"]


# --- 失敗通知: ブランチ名によるシェルインジェクション (DEF-06a) ---

GH_STUB = f"""#!{sys.executable}
import json, sys
with open("gh.json", "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f)
"""


@pytest.mark.parametrize(
    "branch",
    [
        "fix/$(id)",
        "fix/$(echo${IFS}PWNED)",
        "fix/$(touch${IFS}pwned)",
        "fix/`touch${IFS}pwned`",
        'fix/";touch${IFS}pwned;"',
        "fix/100%s$HOME",
    ],
)
@pytest.mark.parametrize("key", [("validate.yml", "validate"), ("generate-index.yml", "generate")], ids=lambda k: k[0])
def test_failure_notification_treats_branch_name_as_text(tmp_path, key, branch):
    assert subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True).returncode == 0
    context = {
        "github.workflow": WORKFLOWS[key[0]]["name"],
        "github.ref_name": branch,
        "github.sha": "0123abc",
        "github.server_url": "https://github.example",
        "github.repository": "owner/repo",
        "github.run_id": "42",
        "secrets.GITHUB_TOKEN": "dummy",
    }

    def expand(text):
        """GitHub と同じく、式を値へそのまま置き換える。run に式が戻れば、ここで注入が再現する。"""
        return re.sub(r"\$\{\{\s*(.+?)\s*\}\}", lambda match: context[match[1]], text)

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/gh").write_text(GH_STUB, encoding="utf-8")
    (tmp_path / "bin/gh").chmod(0o755)
    (step,) = [step for step in JOBS[key]["steps"] if "gh issue create" in step.get("run", "")]
    assert step["if"] == "failure()"
    result = run_script(
        tmp_path, expand(step["run"]), **{name: expand(value) for name, value in step.get("env", {}).items()}
    )

    assert result.returncode == 0, result.stderr
    body = f"ブランチ: {branch}\nコミット: 0123abc\n実行: https://github.example/owner/repo/actions/runs/42"
    assert json.loads((tmp_path / "gh.json").read_text(encoding="utf-8")) == [
        "issue", "create", "--title", f"[CI失敗] {context['github.workflow']}", "--body", body, "--label", "ci-failure",
    ]  # fmt: skip
    assert not (tmp_path / "pwned").exists()


# --- リンク確認: 誤検知のIssueと、異常終了の見逃し (DEF-06b / D6) ---

ISSUE_STEP = "リンク切れをIssueで報告"
CRASH_STEP = "チェック自体の異常終了を確認"


@pytest.fixture()
def link_server():
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200 if self.path == "/ok" else 404)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def condition_holds(condition, outputs):
    """このジョブが使う「出力の比較を && でつないだ式」だけを評価する。"""
    results = []
    for clause in condition.split(" && "):
        match = re.fullmatch(r"steps\.check\.outputs\.(\w+) (==|!=) '(\w*)'", clause)
        assert match, clause
        results.append((outputs.get(match[1], "") == match[3]) is (match[2] == "=="))
    return all(results)


@pytest.mark.parametrize(
    ("scenario", "exit_code", "report", "next_steps"),
    [
        ("healthy", "0", "", []),
        ("broken", "1", "entry.md|404 ", [ISSUE_STEP]),
        ("crashed", "1", "", [CRASH_STEP]),
        ("missing-script", "2", "", [CRASH_STEP]),
    ],
)
def test_link_check_reports_only_broken_links(tmp_path, link_server, scenario, exit_code, report, next_steps):
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    if scenario == "missing-script":
        (tmp_path / "scripts/check_links.py").unlink()
    url = {"healthy": f"{link_server}/ok", "crashed": "[閉じていない"}.get(scenario, f"{link_server}/missing")
    (tmp_path / "entries").mkdir()
    (tmp_path / "entries/entry.md").write_text(f"---\nurl: {url}\n---\n", encoding="utf-8")

    steps = JOBS["check-links.yml", "check-links"]["steps"]
    (check,) = [step for step in steps if step.get("id") == "check"]
    result = run_script(tmp_path, check["run"], GITHUB_OUTPUT="output")

    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text(encoding="utf-8").splitlines())
    assert outputs == {"exit_code": exit_code, "has_broken_links": str(bool(report)).lower()}
    written = (tmp_path / "broken_links.txt").read_text(encoding="utf-8")
    assert written.startswith(report) and len(written.splitlines()) == bool(report)
    # 進捗と例外は、Issue の本文ではなくジョブのログに残す。
    log = {"crashed": "Traceback", "missing-script": "No such file"}.get(scenario, "URLチェック開始: 1件")
    assert log in result.stderr

    following = [step for step in steps[steps.index(check) + 1 :] if condition_holds(step["if"], outputs)]
    assert [step["name"] for step in following] == next_steps
    if next_steps == [CRASH_STEP]:
        assert run_script(tmp_path, following[0]["run"]).returncode == 1
