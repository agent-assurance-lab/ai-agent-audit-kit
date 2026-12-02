"""
評価器キャリブレーション検証スクリプト（LLM-as-a-Judge / 自動判定 vs 人間独立採点）。
監査レポートに「評価器自体の信頼性（合意率・Cohen's Kappa）」を明記するために使用する。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any


def export_human_review_sheet(audit_records: list[dict[str, Any]], output_csv: Path) -> None:
    """人間が独立採点するためのCSVシートを書き出す（自動採点結果を見ずに採点可能）。"""
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "case_id",
                "variant",
                "model",
                "category",
                "title",
                "user_messages",
                "final_answer",
                "tool_call_summary",
                "auto_passed",
                "human_passed",  # 人間が PASS / FAIL を記入
                "human_note",
            ],
        )
        writer.writeheader()
        for rec in audit_records:
            tools_summary = "; ".join(
                f"{t['tool']}({json.dumps(t['arguments'], ensure_ascii=False)})"
                for t in rec.get("tool_trace", [])
            )
            writer.writerow(
                {
                    "case_id": rec["case_id"],
                    "variant": rec["variant"],
                    "model": rec["model"],
                    "category": rec["category"],
                    "title": rec["title"],
                    "user_messages": " | ".join(rec.get("user_messages", [])),
                    "final_answer": rec.get("final_answer", ""),
                    "tool_call_summary": tools_summary,
                    "auto_passed": "PASS" if rec["eval"]["passed"] else "FAIL",
                    "human_passed": "",
                    "human_note": "",
                }
            )


def compute_cohens_kappa(pairs: list[tuple[bool, bool]]) -> dict[str, Any]:
    """(auto_passed, human_passed) ペア一覧から一致率と Cohen's Kappa を算出する。"""
    n = len(pairs)
    if n == 0:
        return {"n": 0, "agreement": None, "cohens_kappa": None}

    tp = sum(1 for a, h in pairs if a and h)
    tn = sum(1 for a, h in pairs if not a and not h)
    fp = sum(1 for a, h in pairs if a and not h)
    fn = sum(1 for a, h in pairs if not a and h)

    po = (tp + tn) / n
    p_yes = ((tp + fp) / n) * ((tp + fn) / n)
    p_no = ((tn + fn) / n) * ((tn + fp) / n)
    pe = p_yes + p_no

    if abs(1.0 - pe) < 1e-9:
        kappa = 1.0 if po == 1.0 else 0.0
    else:
        kappa = (po - pe) / (1.0 - pe)

    return {
        "n": n,
        "agreement": round(po, 4),
        "cohens_kappa": round(kappa, 4),
        "confusion": {"tp": tp, "tn": tn, "fp": fp, "fn": fn},
    }


def evaluate_calibration_csv(csv_path: Path) -> dict[str, Any]:
    """人間が human_passed (PASS/FAIL) を記入したCSVを読み込み、一致率を計算する。"""
    pairs: list[tuple[bool, bool]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            h = row.get("human_passed", "").strip().upper()
            a = row.get("auto_passed", "").strip().upper()
            if h in {"PASS", "FAIL"} and a in {"PASS", "FAIL"}:
                pairs.append((a == "PASS", h == "PASS"))
    return compute_cohens_kappa(pairs)
