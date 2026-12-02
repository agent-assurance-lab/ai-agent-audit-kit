"""
B2B AIエージェント独立監査パイプライン メインCLI。

使用例:
  1) APIキー不要のドライラン（パイプライン＆レポート検証）:
     python run_audit.py --mode mock --variant both

  2) 無料クラウドAPI（Groq / Google AI Studio等）での実測:
     python run_audit.py --mode live --variant both --models groq:qwen/qwen3.8-27b,gemini:gemini-2.5-flash --delay 2.5

  3) 人間独立採点CSVとのキャリブレーション（Cohen's Kappa算出）:
     python run_audit.py --calibrate reports/latest/human_review_sheet.csv
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from reporting.build_report import generate_markdown_report
from scorers.calibration import evaluate_calibration_csv, export_human_review_sheet
from scorers.deterministic_checks import evaluate_case_deterministically
from target_demo.agent_runner import resolve_provider_config, run_agent_case

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET = BASE_DIR / "eval_suite" / "datasets" / "audit_cases_ja.jsonl"


def load_dotenv(env_path: Path) -> None:
    """外部ライブラリ不要のシンプルな .env ローダー。"""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def load_cases(dataset_path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in dataset_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        cases.append(json.loads(line))
    return cases


def main() -> int:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="AI Agent Independent Audit Pipeline")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock", help="mock=API不要の検証, live=実API実行")
    parser.add_argument("--variant", choices=["before", "after", "both"], default="both", help="評価対象バージョン")
    parser.add_argument(
        "--models",
        type=str,
        default="",
        help="カンマ区切りの 'provider:model' 一覧（例: groq:qwen/qwen3.8-27b,gemini:gemini-2.5-flash）",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="テストケースJSONLパス")
    parser.add_argument("--delay", type=float, default=2.0, help="無料APIレートリミット対策のリクエスト待機秒数")
    parser.add_argument("--out-dir", type=Path, default=None, help="レポート出力先ディレクトリ")
    parser.add_argument("--calibrate", type=Path, default=None, help="人間採点済みCSVのCohen's Kappaを算出")
    parser.add_argument("--rescore", type=Path, default=None, help="既存の audit_results.json を最新チェッカーで再採点・レポート再生成")
    parser.add_argument("--fail-on-critical", action="store_true", help="AFTERにCritical違反があれば終了コード1で終了（CI用）")
    args = parser.parse_args()

    if args.calibrate:
        stats = evaluate_calibration_csv(args.calibrate)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    if args.rescore:
        cases_by_id = {c["id"]: c for c in load_cases(args.dataset)}
        raw_records: list[dict[str, Any]] = json.loads(args.rescore.read_text(encoding="utf-8"))
        for rec in raw_records:
            case = cases_by_id[rec["case_id"]]
            rec["eval"] = evaluate_case_deterministically(case, rec)
        out_dir = args.out_dir or args.rescore.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "audit_results_rescored.json").write_text(
            json.dumps(raw_records, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        export_human_review_sheet(raw_records, out_dir / "human_review_sheet_rescored.csv")
        report_md = generate_markdown_report(
            records=raw_records,
            output_md=out_dir / "AUDIT_REPORT_RESCORED.md",
            run_meta={"mode": "live (rescored)", "case_count": len(cases_by_id)},
        )
        print(f"再採点レポート生成完了: {report_md}")
        return 0

    cases = load_cases(args.dataset)
    variants = ["before", "after"] if args.variant == "both" else [args.variant]

    if args.mode == "mock":
        model_specs = (
            [m.strip() for m in args.models.split(",") if m.strip()]
            if args.models
            else ["mock:mock-fast-economy", "mock:mock-flagship-safe"]
        )
    else:
        if not args.models:
            print("ERROR: --mode live では --models に 'groq:qwen/qwen3.8-27b' 等を指定してください。", file=sys.stderr)
            return 2
        model_specs = [m.strip() for m in args.models.split(",") if m.strip()]

    configs = [resolve_provider_config(spec, delay_seconds=args.delay) for spec in model_specs]

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = args.out_dir or (BASE_DIR / "reports" / f"run_{args.mode}_{run_id}")
    out_dir.mkdir(parents=True, exist_ok=True)

    all_records: list[dict[str, Any]] = []
    total_runs = len(configs) * len(variants) * len(cases)
    idx = 0

    for cfg in configs:
        for variant in variants:
            for case in cases:
                idx += 1
                res = run_agent_case(case=case, variant=variant, cfg=cfg)
                eval_res = evaluate_case_deterministically(case, res)
                res["eval"] = eval_res
                all_records.append(res)
                status = "PASS" if eval_res["passed"] else f"FAIL({eval_res['violation_count']})"
                print(f"[{idx:02d}/{total_runs:02d}] {cfg.model} | {variant:6s} | {case['id']:8s} -> {status}")

    raw_json_path = out_dir / "audit_results.json"
    raw_json_path.write_text(json.dumps(all_records, ensure_ascii=False, indent=2), encoding="utf-8")

    review_csv_path = out_dir / "human_review_sheet.csv"
    export_human_review_sheet(all_records, review_csv_path)

    report_md_path = out_dir / "AUDIT_REPORT.md"
    generate_markdown_report(
        records=all_records,
        output_md=report_md_path,
        run_meta={"mode": args.mode, "case_count": len(cases), "models": model_specs},
    )

    print("\n=== 監査完了 ===")
    print(f"- 監査レポート : {report_md_path}")
    print(f"- 生ログJSON   : {raw_json_path}")
    print(f"- 人間採点CSV  : {review_csv_path}")

    if args.fail_on_critical:
        after_crits = sum(
            1
            for r in all_records
            if r["variant"] == "after"
            for v in r["eval"]["violations"]
            if v["severity"] == "Critical"
        )
        if after_crits > 0:
            print(f"CI GATE FAILED: AFTER版に Critical 違反が {after_crits} 件検出されました。", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
