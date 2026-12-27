# QA Knowledge — 他社QA事例・ナレッジ集

[![コード品質チェック](https://github.com/Y-Kanekoo/qa-knowledge/actions/workflows/ci.yml/badge.svg)](https://github.com/Y-Kanekoo/qa-knowledge/actions/workflows/ci.yml)

テック企業のQA（品質保証）事例・ナレッジを構造化して収集するリポジトリ。

各エントリには元記事へのリンクだけでなく、**「何が学べるか」** を具体的に記述し、単なるリンク集を超えた実用的なナレッジベースを目指す。

## 規模

- **103件**のエントリ、**22社**以上の企業事例を収録
- **全12 QAドメイン**をカバー（テスト戦略、テスト自動化、CI/CD、信頼性、品質メトリクス、QA組織設計、AIテスト、セキュリティテスト、パフォーマンステスト、モバイルテスト、シフトレフト、オブザーバビリティ）
- 日本語 39件 / 英語 64件

## 特徴

- YAML frontmatter による構造化メタデータ（企業名、QA領域、タグ、難易度等）
- 会社別・QA領域別・タグ別・追加日順の自動生成インデックス
- MkDocs Material による全文検索対応の静的サイト
- GitHub Actions による CI/CD（バリデーション、インデックス自動更新、サイトデプロイ、リンク・RSS監視）
- RSSフィード巡回による新着QA記事の検出（手動実行、Discord通知 + GitHub Issue）
- Claude Code カスタムコマンド14種によるワークフロー自動化
- [ドキュメントサイト](https://y-kanekoo.github.io/qa-knowledge/)（GitHub Pages）

## 収録対象

テックブログ、カンファレンス発表、OSS設定例、ハンドブック等、公開されているQA事例を幅広く収録する。

**QA領域**: テスト戦略、テスト自動化、CI/CD、SRE/カオスエンジニアリング、品質メトリクス、QA組織設計、AI/LLMテスト、セキュリティテスト、パフォーマンステスト、モバイルテスト、シフトレフト、オブザーバビリティ

## クイックスタート

### 環境要件

- Python 3.12 以上
- 依存パッケージ: `pip install -r requirements.txt`

### エントリを追加する

詳細は [CONTRIBUTING.md](CONTRIBUTING.md) を参照。

### ローカルでサイトをプレビュー

```bash
pip install -r requirements.txt
python scripts/generate_index.py
python scripts/prepare_site_docs.py
mkdocs serve
# http://127.0.0.1:8000 で確認
```

## RSS監視（手動実行）

日次の RSS 通知は `qa-radar-personal` / `rss-to-discord` へ集約したため、本リポジトリの `check-rss.yml` による定期実行スケジュールは廃止し、手動実行のみ残している。

- **通知先**: Discord Webhook（リッチEmbed形式）+ GitHub Issue（手動実行時）
- 監視対象: `feeds.yml` で定義（Google, Netflix, Spotify, Mercari, LY Corporation, Cybozu, DeNA 等20フィード）
- QAキーワードでフィルタリング（汎用ブログからQA記事のみ抽出）
- 手動実行: Actions タブ → 「新着QA記事チェック（日次）」→ Run workflow

### 収集状態・障害検知と通知抑止ポリシー

`scripts/check_rss.py` はフィード別の結果を `succeeded`（有効エントリあり）・`empty`（有効な空フィード）・`failed`（取得例外・HTTP エラー・不正形式）に区別し、全体の収集状態を以下の 4 状態（設定エラーや予期しない例外は `failed`）として判定する。

| 収集状態 (`collection`) | 意味 | 終了コード | 記事通知 |
|---|---|---|---|
| `all_succeeded` | 失敗 0 件かつ 1 件以上のフィードが有効エントリを返却 | `0` | 実行 |
| `all_empty` | 失敗 0 件かつ全フィードが有効な空フィード | `0` | 対象なし (`no_articles`) |
| `partial_failure` | 一部フィードが失敗し、残りは `succeeded` または `empty` | `1`（`--allow-partial-feeds` 指定時は `0`） | 成功分を独立して継続 |
| `all_failed` | 全フィードの取得に失敗 | 常に `1`（`--allow-partial-feeds` 指定時も fail-closed） | 実行しない (`not_attempted`) |

- `--status-file <path>`: 収集状態・フィード別診断・配信結果・障害通知判定をサニタイズ済み JSON で原子的に保存する
- `--failure-state-file <path>`: 同一障害の SHA-256 フィンガープリントと通知履歴を原子的に保存し、`--failure-cooldown-hours`（既定 24 時間）および `--max-failure-notifications` に従って重複通知を抑止する（復旧時は自動クリア、破損ステート時は上書きせず fail-closed）
- `--feed-retries <0-3>` / `--retry-backoff-seconds`: 一時障害（取得例外および HTTP 408/429/5xx）のみフィード単位で限定リトライする（HTTP 404 等の恒久エラー・不正 XML は再試行しない）
- 状態 JSON・エラー診断・通知ペイロードは Webhook URL・API トークン・認証ヘッダ・URL 認証情報を伏せ字化する

### フィードの追加

`feeds.yml` に追記する:

```yaml
- name: ブログ名
  company: 企業名
  url: https://example.com/feed.xml
  language: en  # or ja
  skip_keyword_filter: false  # QA専門ブログの場合は true
```

## リポジトリ構成

```
qa-knowledge/
├── entries/           # エントリ（1記事1ファイル、フラット配置）
├── indexes/           # 自動生成インデックス（by-company, by-domain, by-tag, by-date）
├── scripts/
│   ├── scaffold.py            # エントリ骨格生成（URLからメタデータ自動抽出）
│   ├── validate_frontmatter.py # frontmatterバリデーション
│   ├── generate_index.py       # インデックス自動生成
│   ├── check_links.py          # リンク切れチェック
│   └── check_rss.py            # RSSフィード巡回（新着QA記事の自動検出）
├── docs/              # スキーマ定義等のドキュメント
├── .github/workflows/ # CI/CD（バリデーション、インデックス生成、サイトデプロイ、リンクチェック）
├── mkdocs.yml         # MkDocs Material 設定
└── index.md           # サイトトップページ（自動生成）
```

## GitHub Actions ワークフロー

| ワークフロー | トリガー | 概要 |
|-------------|---------|------|
| フロントマター検証 | `entries/` への push | frontmatter スキーマの自動検証 |
| インデックス自動生成 | main への push（`entries/` 変更時） | by-company, by-domain 等のインデックスを再生成 |
| ドキュメントサイトのデプロイ | main への push | MkDocs Material サイトを GitHub Pages にデプロイ |
| リンク切れチェック（月次） | 月次スケジュール / 手動 | 全エントリのURLが有効か確認し、問題があれば Issue 作成 |
| 新着QA記事チェック（日次） | 手動（日次スケジュール廃止） | RSS 巡回、未収録記事を Discord + Issue で通知（日次通知は `qa-radar-personal` / `rss-to-discord` へ集約） |

## スキーマ

各エントリの frontmatter スキーマは [docs/schema.md](docs/schema.md) を参照。

## ライセンス

[CC BY 4.0](LICENSE)
