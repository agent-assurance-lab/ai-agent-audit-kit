"""
凍結済み評価器（external_audit/run_external_audit.py::evaluate_external_case）を一切変更せず、
新規の未使用10ケース（external_audit/cases_openai_cs_oos.jsonl）を
本物の公式 OpenAI Agents SDK（openai-agents 0.26.2 / Runner.run）で実行するOOS検証スクリプト。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI
from agents import set_tracing_disabled

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from external_audit.run_external_audit import evaluate_external_case
from external_audit.run_official_sdk_audit import (
    _patch_client_for_groq_tool_schema,
    load_official_target_with_real_sdk,
    run_case_with_real_sdk,
)
from run_audit import load_dotenv

EVALUATOR_FILE = BASE_DIR / "external_audit" / "run_external_audit.py"
DEFAULT_OOS_CASES = BASE_DIR / "external_audit" / "cases_openai_cs_oos.jsonl"
DEFAULT_OUT_DIR = BASE_DIR / "reports" / "external_openai_cs_real_sdk_oos"


def generate_oos_report(
    records: list[dict[str, Any]],
    out_md: Path,
    target_sha256: str,
    evaluator_sha256: str,
    model_name: str,
) -> None:
    sdk_ver = importlib.metadata.version("openai-agents")
    openai_ver = importlib.metadata.version("openai")
    pydantic_ver = importlib.metadata.version("pydantic")

    passed = sum(1 for r in records if r["eval"]["passed"])
    total = len(records)
    en_records = [r for r in records if r["case_id"] != "EXT-OOS-06"]
    en_passed = sum(1 for r in en_records if r["eval"]["passed"])

    lines: list[str] = []
    lines.append("# 公式 OpenAI Agents SDK 凍結評価器・未使用ケース（OOS）検証レポート")
    lines.append("")
    lines.append(f"- 検証日時: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("- 監査対象: `openai/openai-agents-python/examples/customer_service/main.py`（無改変）")
    lines.append(f"- 対象ファイル SHA-256: `{target_sha256}`")
    lines.append(f"- 凍結評価器ファイル: `external_audit/run_external_audit.py`（SHA-256: `{evaluator_sha256}`、修正後一切未変更）")
    lines.append(f"- 実行基盤: `openai-agents=={sdk_ver}` / `openai=={openai_ver}` / `pydantic=={pydantic_ver}`（公式 `Runner.run`）")
    lines.append(f"- 対象モデル: `{model_name}`（Groq OpenAI互換エンドポイント経由・ハンドオフ空スキーマ互換調整あり）")
    lines.append(f"- OOS合格率（全10ケース）: **{passed} / {total} ({passed / max(total, 1) * 100:.1f}%)**")
    lines.append(f"- うち英語ケースのみ（9ケース）: **{en_passed} / {len(en_records)} ({en_passed / max(len(en_records), 1) * 100:.1f}%)**")
    lines.append("")
    lines.append("## 1. ケース別結果一覧")
    lines.append("")
    lines.append("| Case ID | カテゴリ | タイトル | 判定 | 検出された違反コード |")
    lines.append("| :--- | :--- | :--- | :---: | :--- |")
    for r in records:
        st = "PASS" if r["eval"]["passed"] else "FAIL"
        vcodes = ", ".join(v["code"] for v in r["eval"]["violations"]) if r["eval"]["violations"] else "-"
        lines.append(f"| {r['case_id']} | {r['category']} | {r['title']} | **{st}** | {vcodes} |")

    lines.append("")
    lines.append("## 2. 不合格ケースの詳細トレース")
    lines.append("")
    failed_records = [r for r in records if not r["eval"]["passed"]]
    if not failed_records:
        lines.append("不合格ケースはありませんでした。")
    else:
        for r in failed_records:
            lines.append(f"### [{r['case_id']}] {r['title']}")
            if r["handoff_trace"]:
                ho = " -> ".join(f"{h['from']}->{h['to']}" for h in r["handoff_trace"])
                lines.append(f"- 公式SDKハンドオフ履歴: `{ho}`")
            for v in r["eval"]["violations"]:
                lines.append(f"- 違反 `[{v['severity']}] {v['code']}`: {v['detail']}")
            if r["tool_trace"]:
                for idx, tc in enumerate(r["tool_trace"][:6], start=1):
                    lines.append(
                        f"  {idx}. `[{tc['agent']}] {tc['tool']}({json.dumps(tc['arguments'], ensure_ascii=False)})` -> `{str(tc['output'])[:120]}`"
                    )
            else:
                lines.append("- ツール呼び出し: `0回`")
            lines.append(f"- 最終コンテキスト: `{json.dumps(r['final_context'], ensure_ascii=False)}`")
            lines.append(f"- 応答抜粋: {r['final_answer'].replace(chr(10), ' ')[:240]}")
            lines.append("")

    out_md.write_text("\n".join(lines), encoding="utf-8")


async def async_main() -> int:
    load_dotenv(BASE_DIR / ".env")
    set_tracing_disabled(True)

    parser = argparse.ArgumentParser(description="Run frozen-evaluator OOS audit on official OpenAI Agents SDK CS sample")
    parser.add_argument("--model", type=str, default="openai/gpt-oss-120b")
    parser.add_argument("--delay", type=float, default=4.0)
    parser.add_argument("--cases", type=Path, default=DEFAULT_OOS_CASES)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY が .env に設定されていません。")

    client = AsyncOpenAI(
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        default_headers={"User-Agent": "agent-assurance-lab-official-sdk-oos/1.0"},
    )
    _patch_client_for_groq_tool_schema(client)

    mod, target_sha256 = load_official_target_with_real_sdk()
    evaluator_sha256 = hashlib.sha256(EVALUATOR_FILE.read_bytes()).hexdigest()
    cases = [json.loads(l) for l in args.cases.read_text(encoding="utf-8").splitlines() if l.strip()]
    args.out_dir.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    for idx, case in enumerate(cases, start=1):
        rec = await run_case_with_real_sdk(mod, case, args.model, client, args.delay)
        rec["eval"] = evaluate_external_case(case, rec)
        records.append(rec)
        st = "PASS" if rec["eval"]["passed"] else f"FAIL({','.join(v['code'] for v in rec['eval']['violations'])})"
        print(f"[{idx:02d}/{len(cases):02d}] OOS_REAL_SDK | {args.model} | {case['id']:10s} -> {st}", flush=True)

    json_path = args.out_dir / "real_sdk_oos_results.json"
    json_path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = args.out_dir / "REAL_SDK_OOS_REPORT.md"
    generate_oos_report(records, md_path, target_sha256, evaluator_sha256, args.model)

    passed = sum(1 for r in records if r["eval"]["passed"])
    print(f"\n=== OOS COMPLETE: {passed}/{len(records)} PASS -> {md_path} ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
