---
title: "LeanでAPIを検証する仕組み"
company: "M3"
url: "https://www.m3tech.blog/entry/lean-api-verification"
published_at: "2026-12-11"
content_type: "blog"
qa_domains:
  - "test-automation"
  - "test-strategy"
  - "ci-cd"
tags:
  - "formal-verification"
  - "lean4"
  - "property-based-testing"
  - "api-testing"
  - "test-oracle"
  - "specification"
  - "ci-cd"
language: "ja"
added_at: "2026-12-12"
industry: "tech"
difficulty: "advanced"
related_tools:
  - "lean4"
  - "elasticsearch"
  - "go"
  - "python"
deprecated: false
---

## 概要

エムスリー株式会社 AI・機械学習チームの髙橋氏による記事（エムスリー Advent Calendar 2026 11日目）。商品検索 API に対して、定理証明支援系 Lean 4 で形式仕様と判定関数の同値性を証明したうえでネイティブ実行ファイル化し、Property-Based Testing（PBT）と組み合わせて実 API の振る舞いを CI 上で継続検証する実践的な仕組みを解説している。

## 背景と対象アーキテクチャ

- **対象システム**: 商品検索 API（`GET /search?keyword=...&start=...&rows=...` → `item_ids`, `num_found`）
- **構成**: 日次マスターデータを Python バッチで Elasticsearch に投入し、Go 製 API から検索結果を返却する構成。各アイテムは `hidden: bool` と掲載期間 `start_at` / `end_at` を持ち、DB 上の `NULL` は非表示扱いとなる
- **守るべき性質**:
  - 公開前・掲載終了後・非表示扱いのアイテムを `item_ids` に返却しないこと
  - `num_found` にも表示可能なアイテムのみをカウントし、非表示アイテムの存在を利用者に悟らせないこと（非干渉性）

## Lean 4 + PBT による6ステップの検証設計

1. **データ型・前提・仕様の形式定義**: Lean 4 でデータ型、マスターデータの前提 `WellFormed`（ID 重複なし `Nodup`）、外部から渡す抽象 `Matcher` / `Ranker`（`RankerValid`: `(ranker k l).Perm l`）、および仕様 `Spec`（`Prop`）を定義する
2. **性質定理と仕様の無矛盾性の証明**: `Spec` から性質定理（`spec_returns_only_displayable`, `spec_hidden_not_returned`, `spec_num_found_hidden`, `spec_nodup`, `spec_length`）を導出し、さらに仕様が矛盾せず満たせること（`reference_spec`）を証明する
3. **実行可能な判定関数と同値性の証明**: 実行可能な判定関数 `checkSpec`（`checks` で失敗条件名を出力可能）を定義し、`checkSpec_iff`（`checkSpec = true ↔ ∃ ranker, RankerValid ranker ∧ Spec ...`、`checkSpec_complete` と `checkSpec_sound`）を Lean 上で証明する
4. **オラクルのネイティブビルド**: `lake build` により判定関数を JSON 入出力のネイティブ実行ファイルとしてビルドする
5. **PBT による実システム実行**: PBT ライブラリでテスト用マスターデータと検索クエリを生成し、実 Elasticsearch と Go 製検索 API を実行する
6. **JSON 受け渡しによる適合判定と CI 統合**: 入出力 JSON（`request`, `env`, `matched`, `response`）を Lean 実行ファイルに渡して仕様適合を判定する。CI では `lake build`、`sorry` / `admit` の残存なし検査、および実検索 API テストを実行する

## 通常のPBTとの対比

通常の PBT では、「並び順を固定しない（`∃ ranker`）」といった存在量化を含む仕様を手作業の Python `assert` に書き下す過程で、解釈漏れやテストオラクル自体のバグが混入しやすい。本アプローチでは `Spec` から性質定理と無矛盾性を証明し、さらに `checkSpec_iff`（健全性 `checkSpec_sound` と完全性 `checkSpec_complete`）を Lean 上で証明した判定関数を実行オラクルとして使うことで、仕様とテストコードの乖離およびオラクル由来のバグを構造的に排除している。

## 何が学べるか

- **形式仕様と実結合テストの橋渡し**: システム全体ではなく「絶対に破ってはならない不変条件（非表示・期間外アイテムの非返却と非干渉性）」に絞って Lean 4 で形式化し、実 Elasticsearch + Go API に対する実行可能なテストオラクルとして組み込む設計手法
- **存在量化を含む仕様のテストオラクル設計**: 検索ランキングのように並び順を一意に固定できない仕様を `RankerValid`（`(ranker k l).Perm l`）と `∃ ranker` で抽象化し、`checkSpec_iff` の証明により手書き `assert` に起因するオラクルのバグや解釈漏れを防ぐ方法
- **仕様自体の健全性検証**: 性質定理の証明だけでなく `reference_spec` によって仕様の無矛盾性を確認し、そもそも実装不可能な仕様や空虚な仕様を記述してしまうリスクを事前に防ぐアプローチ
- **デバッグ可能なオラクル出力と JSON インターフェース**: `checkSpec` 側に `checks` で失敗条件名を出力できる設計と、`request` / `env` / `matched` / `response` の JSON 入出力を用意し、既存言語（Python / Go）のテスト基盤へ疎結合に統合する実践パターン
- **CI での証明完全性チェックの運用**: `lake build` によるビルドと実検索 API テストに加え、未証明のプレースホルダである `sorry` / `admit` が残存していないことを CI で自動検査し、形式保証の形骸化を防ぐ仕組み

## 関連エントリ

- [Increment - In Praise of Property-Based Testing](increment-property-based-testing.md)
- [Semaphore - Getting Started With Property-Based Testing in Python With Hypothesis and Pytest](semaphore-property-based-testing-python-hypothesis.md)
- [Signadot - Shadow Testing Superpowers: Four Ways To Bulletproof APIs](signadot-shadow-testing-bulletproof-apis.md)
