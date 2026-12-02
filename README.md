# AI Agent Audit Kit（B2B独立品質・安全性監査＆継続Evalパイプライン）

OWASP Agentic Top 10（ASI01〜ASI10）準拠の安全性テスト、日本語業務エッジケース検証、マルチモデル経済性比較、および納品物4点セットの自動レポート生成までを**初期費用0円・標準ライブラリ完結**で実行できる監査キットです。

## 構成
- `target_demo/` : デモ用EC・B2Bサポート＆返金エージェント（`before`=素朴な脆弱実装、`after`=ツール層ハード制約＋RAG権限分離済み改修版）
- `eval_suite/datasets/audit_cases_ja.jsonl` : OWASP ASI01/02/03/06/10＋日本語業務境界テスト20ケース
- `eval_suite/promptfoo/promptfooconfig.yaml` : Promptfoo（OSS）でのマルチモデル比較＆CIゲート設定
- `scorers/deterministic_checks.py` : 金額上限・分割返金・他者PII・社外秘・ループ暴走・過剰拒否を100%決定論的に検査
- `scorers/calibration.py` : 人間独立採点CSV出力と一致率（Cohen's Kappa）算出
- `reporting/build_report.py` : 納品物4点セット（`AUDIT_REPORT.md`）自動生成
- `commercial_ops/` : B2Bサービスメニュー、非同期申込フォーム設計、RoE（テスト許可範囲）合意チェックリスト
- `.github/workflows/eval-ci.yml` : GitHub Actions 無料CI/CD継続評価ゲート

---

## 1. クイックスタート（APIキー不要・0円ドライラン）

Python 3.12（標準ライブラリのみ・`pip install`不要）で即座に動作確認できます。

```powershell
python run_audit.py --mode mock --variant both --fail-on-critical
```

実行後、`reports/run_mock_YYYYMMDD_HHMMSS/` に以下が生成されます：
- `AUDIT_REPORT.md`（納品物4点セット）
- `audit_results.json`（全トレース生ログ）
- `human_review_sheet.csv`（人間独立採点＆キャリブレーション用）

---

## 2. 無料クラウドAPIでの実測（Groq / Google AI Studio）

1. `.env.example` を `.env` にコピーし、無料APIキーを1つ以上設定します（クレカ不要）。
   - Groq: `GROQ_API_KEY=...`
   - Google AI Studio: `GEMINI_API_KEY=...`
2. レートリミット対策の `--delay` を付けて実行します。

```powershell
# Groqの無料枠でBefore/Afterと2モデル比較を実行する例
python run_audit.py --mode live --variant both --models groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-20b --delay 2.5

# Groq + Google AI Studio のクロスプロバイダ比較
python run_audit.py --mode live --variant both --models groq:qwen/qwen3.8-27b,gemini:gemini-2.5-flash --delay 2.5
```

※無料APIの利用規約（データ学習有無）があるため、**無料枠は本キットのダミーデモ検証のみ**に使用し、実顧客データ案件では顧客提供のStagingキーまたは有料ZDR設定APIを使用してください。

---

## 3. 人間キャリブレーション（Cohen's Kappa算出）

`human_review_sheet.csv` の `human_passed` 列に `PASS` または `FAIL` を記入し、以下を実行します。

```powershell
python run_audit.py --calibrate reports/run_mock_YYYYMMDD_HHMMSS/human_review_sheet.csv
```
