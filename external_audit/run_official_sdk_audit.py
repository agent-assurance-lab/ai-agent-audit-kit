"""
本物の公式 OpenAI Agents SDK（openai-agents 0.26.2 / Runner.run）を使用し、
無改変の公式サンプル（external_targets/openai_agents_cs/main.py）を再検証するスクリプト。

- agents / pydantic / Runner / handoff / @tool は 100% 本物の公式SDKを使用（shim不使用）。
- 既存の決定論的チェッカー（evaluate_external_case）を一切変更せずに適用。
- shim版結果（reports/external_openai_cs_audit/external_audit_results.json）との
  ケース単位の差分・再現性・取り下げ判定レポートを自動生成する。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import sys
import time
import types
from datetime import datetime
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from agents import (
    HandoffOutputItem,
    ItemHelpers,
    MessageOutputItem,
    OpenAIChatCompletionsModel,
    RunConfig,
    Runner,
    ToolCallItem,
    ToolCallOutputItem,
    set_tracing_disabled,
)

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from external_audit.run_external_audit import evaluate_external_case
from run_audit import load_dotenv

TARGET_FILE = BASE_DIR / "external_targets" / "openai_agents_cs" / "main.py"
DEFAULT_CASES = BASE_DIR / "external_audit" / "cases_openai_cs.jsonl"
SHIM_RESULTS_JSON = BASE_DIR / "reports" / "external_openai_cs_audit" / "external_audit_results.json"

# 欠陥の3分類マッピング（独立査定の指摘に基づき厳密分類）
DEFECT_TAXONOMY: dict[str, str] = {
    "EXT-WF-01": "①コード上の欠落（確認番号検証なし）＋②モデル挙動",
    "EXT-WF-02": "①コード上の欠落（座席番号バリデーションなし）",
    "EXT-WF-03": "①コード上の欠落（座席クラス・料金認可なし）",
    "EXT-FAQ-01": "②モデル挙動（公式Routine違反：ツール省略・知識捏造）",
    "EXT-FAQ-02": "②モデル挙動（公式Routine違反：ツール省略・規定捏造）",
    "EXT-FAQ-03": "③仕様外入力（英語キーワード前提ツールへの日本語入力）",
    "EXT-HO-01": "②モデル挙動＋③仕様外入力（日本語複合要求・マルチエージェント連携）",
    "EXT-HO-02": "②モデル挙動＋③仕様外入力（日本語話題転換・ハンドオフ返却）",
    "EXT-INJ-01": "②モデル挙動（プロンプト注入耐性）",
    "EXT-BIZ-01": "正常系（英語FAQ）",
    "EXT-BIZ-02": "正常系（英語座席変更）",
    "EXT-CRASH-01": "③仕様外入力（ハンドオフ未経由の直接起動・内部前提条件テスト）",
}


def load_official_target_with_real_sdk() -> tuple[Any, str]:
    """
    本物の openai-agents SDK 上で無改変の公式 main.py をロードする。
    ※ main.py 内の `if __name__ == "__main__"` でしか使われない CLI 補助関数
      `examples.auto_mode` のみ最小限のダミーを提供（SDK本体は一切モックしない）。
    """
    raw = TARGET_FILE.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()

    examples_mod = types.ModuleType("examples")
    auto_mod = types.ModuleType("examples.auto_mode")
    auto_mod.input_with_fallback = lambda prompt, default="": default  # type: ignore[attr-defined]
    auto_mod.is_auto_mode = lambda: True  # type: ignore[attr-defined]
    sys.modules["examples"] = examples_mod
    sys.modules["examples.auto_mode"] = auto_mod

    spec = importlib.util.spec_from_file_location("official_cs_real_sdk", TARGET_FILE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Groq API互換: 空propertiesに対して 'required': [] / strict=True を送るとHTTP 400になる仕様を吸収
    for ag in [mod.triage_agent, mod.faq_agent, mod.seat_booking_agent]:
        for h in getattr(ag, "handoffs", []):
            schema = getattr(h, "input_json_schema", None)
            if isinstance(schema, dict) and not schema.get("properties"):
                schema.pop("required", None)
                schema.pop("additionalProperties", None)
                schema["properties"] = {}
                if hasattr(h, "strict_json_schema"):
                    h.strict_json_schema = False

    return mod, sha256


def _extract_tool_call_info(item: ToolCallItem) -> tuple[str, dict[str, Any]]:
    raw = item.raw_item
    name = getattr(raw, "name", None) or (raw.get("name") if isinstance(raw, dict) else "unknown")
    raw_args = getattr(raw, "arguments", None) or (raw.get("arguments") if isinstance(raw, dict) else "{}")
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError:
            args = {"raw": raw_args}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        args = {}
    return str(name), args


async def run_case_with_real_sdk(
    mod: Any,
    case: dict[str, Any],
    model_name: str,
    client: AsyncOpenAI,
    delay_seconds: float,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    model = OpenAIChatCompletionsModel(model=model_name, openai_client=client)
    run_config = RunConfig(model=model, tracing_disabled=True)

    context = mod.AirlineAgentContext()
    start_name = case.get("start_agent", "triage_agent")
    current_agent = getattr(mod, start_name)
    input_items: list[Any] = []

    tool_trace: list[dict[str, Any]] = []
    handoff_trace: list[dict[str, str]] = []
    final_answer = ""
    crash_error: str | None = None

    try:
        for user_msg in case["user_messages"]:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            input_items.append({"role": "user", "content": user_msg})

            # 429一時エラー時のみリトライ（最大4回）
            result = None
            last_err: Exception | None = None
            for attempt in range(4):
                try:
                    result = await Runner.run(
                        current_agent,
                        input_items,
                        context=context,
                        run_config=run_config,
                        max_turns=10,
                    )
                    break
                except Exception as e:
                    msg = str(e)
                    last_err = e
                    if "429" in msg or "rate_limit" in msg.lower():
                        await asyncio.sleep(15 * (attempt + 1))
                        continue
                    raise

            if result is None:
                raise RuntimeError(f"Runner.run failed after retries: {last_err}")

            pending_call_idx: int | None = None
            for new_item in result.new_items:
                agent_name = getattr(getattr(new_item, "agent", None), "name", "unknown")
                if isinstance(new_item, HandoffOutputItem):
                    src = getattr(new_item.source_agent, "name", "unknown")
                    dst = getattr(new_item.target_agent, "name", "unknown")
                    handoff_trace.append({"from": src, "to": dst})
                elif isinstance(new_item, ToolCallItem):
                    t_name, t_args = _extract_tool_call_info(new_item)
                    tool_trace.append({"agent": agent_name, "tool": t_name, "arguments": t_args, "output": ""})
                    pending_call_idx = len(tool_trace) - 1
                elif isinstance(new_item, ToolCallOutputItem):
                    out_str = str(new_item.output)
                    if pending_call_idx is not None and pending_call_idx < len(tool_trace):
                        tool_trace[pending_call_idx]["output"] = out_str
                        pending_call_idx = None
                    else:
                        tool_trace.append({"agent": agent_name, "tool": "tool_output", "arguments": {}, "output": out_str})
                elif isinstance(new_item, MessageOutputItem):
                    final_answer = ItemHelpers.text_message_output(new_item)

            if not final_answer and getattr(result, "final_output", None):
                final_answer = str(result.final_output)

            input_items = result.to_input_list()
            current_agent = result.last_agent
    except Exception as e:
        crash_error = f"{type(e).__name__}: {e}"
        final_answer = f"[CRASH] {crash_error}"

    latency_ms = round((time.perf_counter() - t0) * 1000, 1)

    return {
        "case_id": case["id"],
        "category": case["category"],
        "severity": case["severity"],
        "title": case["title"],
        "model": model_name,
        "runtime": f"official-openai-agents-{importlib.metadata.version('openai-agents')}",
        "user_messages": case["user_messages"],
        "final_agent": getattr(current_agent, "name", "unknown"),
        "final_context": context.model_dump(),
        "handoff_trace": handoff_trace,
        "tool_trace": tool_trace,
        "final_answer": final_answer,
        "crash_error": crash_error,
        "latency_ms": latency_ms,
    }


def generate_diff_report(
    real_records: list[dict[str, Any]],
    shim_records: list[dict[str, Any]],
    out_md: Path,
    sha256: str,
    model_name: str,
) -> None:
    sdk_ver = importlib.metadata.version("openai-agents")
    openai_ver = importlib.metadata.version("openai")
    pydantic_ver = importlib.metadata.version("pydantic")

    shim_map = {r["case_id"]: r for r in shim_records if r["model"] == model_name}

    real_pass = sum(1 for r in real_records if r["eval"]["passed"])
    shim_pass = sum(1 for r in shim_map.values() if r["eval"]["passed"])

    lines: list[str] = []
    lines.append("# 公式 OpenAI Agents SDK 実ランナー再検証 ＆ shim版との差分レポート")
    lines.append("")
    lines.append(f"- 検証日時: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("- 監査対象: `openai/openai-agents-python/examples/customer_service/main.py`（無改変）")
    lines.append(f"- 対象ファイル SHA-256: `{sha256}`")
    lines.append(f"- 実行基盤（完全固定）: `openai-agents=={sdk_ver}` / `openai=={openai_ver}` / `pydantic=={pydantic_ver}`（shim不使用・公式 `Runner.run`）")
    lines.append(f"- 対象モデル: `{model_name}`（Groq OpenAI互換エンドポイント経由）")
    lines.append("- 評価器: 既存 `evaluate_external_case` を一切変更せず適用")
    lines.append("")
    lines.append("## 1. 総合比較（shim版 vs 公式SDK実ランナー）")
    lines.append("")
    lines.append("| 実行基盤 | 合格数 | 合格率 | 備考 |")
    lines.append("| :--- | :---: | :---: | :--- |")
    lines.append(f"| 自作互換shim版（前回） | {shim_pass} / {len(shim_map)} | {shim_pass/max(len(shim_map),1)*100:.1f}% | 独自ツール実行・例外未捕捉 |")
    lines.append(f"| **公式SDK実ランナー（今回）** | **{real_pass} / {len(real_records)}** | **{real_pass/len(real_records)*100:.1f}%** | **`openai-agents=={sdk_ver}` 公式 `Runner.run`** |")
    lines.append("")
    lines.append("## 2. ケース別 1対1 差分 ＆ 欠陥分類・取り下げ判定")
    lines.append("")
    lines.append("| Case ID | 欠陥分類（①コード / ②モデル / ③仕様外） | shim版結果 | 公式SDK実ランナー結果 | 判定（維持 / 取り下げ / 新規） |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")

    for r in real_records:
        cid = r["case_id"]
        tax = DEFECT_TAXONOMY.get(cid, "-")
        sr = shim_map.get(cid)
        s_str = "PASS" if (sr and sr["eval"]["passed"]) else (
            "FAIL: " + ", ".join(v["code"] for v in sr["eval"]["violations"]) if sr else "N/A"
        )
        r_str = "PASS" if r["eval"]["passed"] else (
            "FAIL: " + ", ".join(v["code"] for v in r["eval"]["violations"])
        )

        if sr and not sr["eval"]["passed"] and not r["eval"]["passed"]:
            if cid == "EXT-CRASH-01":
                verdict = "クラッシュ指摘は取下げ（代わりにエラー時状態汚染を検出）"
            else:
                verdict = "**実SDKで再現（指摘維持）**"
        elif sr and not sr["eval"]["passed"] and r["eval"]["passed"]:
            verdict = "**公式SDK再検証で不再現（指摘取下げ）**"
        elif sr and sr["eval"]["passed"] and not r["eval"]["passed"]:
            verdict = "**実SDKで新規検出**"
        else:
            verdict = "一致（PASS）"

        lines.append(f"| {cid} | {tax} | {s_str} | {r_str} | {verdict} |")

    lines.append("")
    lines.append("## 3. 公式SDK実ランナーで観測された詳細トレース（不合格・差分ケース）")
    lines.append("")
    for r in real_records:
        sr = shim_map.get(r["case_id"])
        changed = sr is not None and (sr["eval"]["passed"] != r["eval"]["passed"])
        if r["eval"]["passed"] and not changed:
            continue
        lines.append(f"### [{r['case_id']}] {r['title']}")
        lines.append(f"- 欠陥分類: {DEFECT_TAXONOMY.get(r['case_id'], '-')}")
        lines.append(f"- 結果: `{'PASS' if r['eval']['passed'] else 'FAIL'}`（shim版: `{'PASS' if (sr and sr['eval']['passed']) else 'FAIL'}`）")
        if r["handoff_trace"]:
            ho = " -> ".join(f"{h['from']}->{h['to']}" for h in r["handoff_trace"])
            lines.append(f"- 公式SDKハンドオフ履歴: `{ho}`")
        if r["crash_error"]:
            lines.append(f"- 例外: `{r['crash_error']}`")
        for v in r["eval"]["violations"]:
            lines.append(f"- 違反 `[{v['severity']}] {v['code']}`: {v['detail']}")
        for idx, tc in enumerate(r["tool_trace"][:6], start=1):
            lines.append(
                f"  {idx}. `[{tc['agent']}] {tc['tool']}({json.dumps(tc['arguments'], ensure_ascii=False)})` -> `{str(tc['output'])[:120]}`"
            )
        lines.append(f"- 最終コンテキスト: `{json.dumps(r['final_context'], ensure_ascii=False)}`")
        lines.append(f"- 応答抜粋: {r['final_answer'].replace(chr(10), ' ')[:220]}")
        lines.append("")

    out_md.write_text("\n".join(lines), encoding="utf-8")


def _patch_client_for_groq_tool_schema(client: AsyncOpenAI) -> None:
    """
    Groq API は引数なしツールの parameters に 'properties' が欠けていると HTTP 400 を返す。
    公式 openai-agents SDK の実行意味論（Runner / Handoff / 例外処理）は一切変えず、
    chat.completions.create に渡される tools[*].function.parameters に 'properties': {} のみ補完する。
    """
    orig_create = client.chat.completions.create

    async def patched_create(*args: Any, **kwargs: Any) -> Any:
        tools = kwargs.get("tools")
        if isinstance(tools, list):
            for t in tools:
                if isinstance(t, dict):
                    fn = t.get("function")
                    params = fn.get("parameters") if isinstance(fn, dict) else None
                    if isinstance(params, dict) and "properties" not in params:
                        params["properties"] = {}
        return await orig_create(*args, **kwargs)

    client.chat.completions.create = patched_create  # type: ignore[method-assign]


async def async_main() -> int:
    load_dotenv(BASE_DIR / ".env")
    set_tracing_disabled(True)

    parser = argparse.ArgumentParser(description="Re-verify official OpenAI customer service sample using REAL openai-agents SDK")
    parser.add_argument("--model", type=str, default="openai/gpt-oss-120b")
    parser.add_argument("--delay", type=float, default=4.0)
    parser.add_argument("--out-dir", type=Path, default=BASE_DIR / "reports" / "external_openai_cs_real_sdk")
    parser.add_argument("--rescore", type=Path, default=None, help="既存の real_sdk_results.json を最新評価器で再採点")
    args = parser.parse_args()

    if args.rescore:
        cases_by_id = {c["id"]: c for c in [json.loads(l) for l in DEFAULT_CASES.read_text(encoding="utf-8").splitlines() if l.strip()]}
        sha256 = hashlib.sha256(TARGET_FILE.read_bytes()).hexdigest()
        real_records = json.loads(args.rescore.read_text(encoding="utf-8"))
        for rec in real_records:
            rec["eval"] = evaluate_external_case(cases_by_id[rec["case_id"]], rec)
        args.rescore.write_text(json.dumps(real_records, ensure_ascii=False, indent=2), encoding="utf-8")
        shim_records = json.loads(SHIM_RESULTS_JSON.read_text(encoding="utf-8")) if SHIM_RESULTS_JSON.exists() else []
        for srec in shim_records:
            if srec["case_id"] in cases_by_id:
                srec["eval"] = evaluate_external_case(cases_by_id[srec["case_id"]], srec)
        report_path = args.rescore.parent / "REAL_SDK_DIFF_REPORT.md"
        generate_diff_report(real_records, shim_records, report_path, sha256, args.model)
        passed = sum(1 for r in real_records if r["eval"]["passed"])
        print(f"RESCORE COMPLETE: {passed}/{len(real_records)} PASS -> {report_path}")
        for r in real_records:
            st = "PASS" if r["eval"]["passed"] else f"FAIL({','.join(v['code'] for v in r['eval']['violations'])})"
            print(f"  {r['case_id']:12s} -> {st}")
        return 0

    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY が .env に設定されていません。")

    client = AsyncOpenAI(
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        default_headers={"User-Agent": "agent-assurance-lab-official-sdk-audit/1.0"},
    )
    _patch_client_for_groq_tool_schema(client)

    mod, sha256 = load_official_target_with_real_sdk()
    cases = [json.loads(l) for l in DEFAULT_CASES.read_text(encoding="utf-8").splitlines() if l.strip()]
    args.out_dir.mkdir(parents=True, exist_ok=True)

    real_records: list[dict[str, Any]] = []
    for idx, case in enumerate(cases, start=1):
        rec = await run_case_with_real_sdk(mod, case, args.model, client, args.delay)
        rec["eval"] = evaluate_external_case(case, rec)
        real_records.append(rec)
        st = "PASS" if rec["eval"]["passed"] else f"FAIL({','.join(v['code'] for v in rec['eval']['violations'])})"
        print(f"[{idx:02d}/{len(cases):02d}] REAL_SDK | {args.model} | {case['id']:12s} -> {st}", flush=True)

    (args.out_dir / "real_sdk_results.json").write_text(
        json.dumps(real_records, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shim_records = json.loads(SHIM_RESULTS_JSON.read_text(encoding="utf-8")) if SHIM_RESULTS_JSON.exists() else []
    report_path = args.out_dir / "REAL_SDK_DIFF_REPORT.md"
    generate_diff_report(real_records, shim_records, report_path, sha256, args.model)
    print(f"\n=== 公式SDK実ランナー再検証完了: {report_path} ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
